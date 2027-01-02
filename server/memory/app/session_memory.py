"""What a coding session was served of memory, for the reads of one session and of the list
of them. Nothing here checks a role. The reads of one session take the namespaces the caller
checked and keep to its own receipts outside those it administers; `served_namespaces` and
`served_counts` find namespaces, which the caller checks before it answers with them.

A receipt names a memory key, not a row the caller can be shown to read, so where the
caller's label scope may hide a row of a namespace (`judged_in`), a receipt there is served,
counted and listed only where the caller is served every row of its key, under the
namespace's own name and its derived shadow (`receipt_reads._EVERY_ROW_SERVED`), once
ClickHouse holds every memory row Postgres committed there under its authority, whoever
reads it (`_every_row_published`); a wait that fails withholds those namespaces' receipts.
A caller whose scope hides no row of a namespace is served its receipts as they are. A
scope that cannot be loaded raises, and nothing is served."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from typing import NamedTuple

from server.core import label_scope, naming, pg, request_work
from server.core.ch import op_named, sequential_reads
from server.core.diagnostics import private_work
from server.core.label_scope import LabelScope
from server.core.naming import ANONYMOUS_IDS
from server.core.session_sql import SessionRows
from server.memory.app import key_holders
from server.memory.app.search import pg_validation
from server.memory.domain.session_memory import ServedNow, Serving, served_now
from server.memory.store import reads, receipt_reads, usage
from server.memory.store.receipt_reads import Judged
from server.observability import degradations


class Servings(NamedTuple):
    """What `servings` answers: the memories, whether there are more than it lists, and
    the error of a wait for publication that failed, whose namespaces' receipts it left
    out."""

    served: list[Serving]
    cut: bool
    withheld: Exception | None


# The namespaces one read of `served_namespaces` lists; one past it says there are more.
NAMESPACES_MAX = receipt_reads.NAMESPACES_MAX


async def served_namespaces(
    org: str,
    session_id: str,
    runs: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    after: str = "",
    among: Sequence[str] | None = None,
) -> list[str]:
    """The namespaces the session was served memories from whose names sort after `after`,
    in `among` where it is given, unchecked and unjudged, in name order, at most
    NAMESPACES_MAX + 1: one past the bound says the next page starts after the last."""
    return await receipt_reads.receipt_namespaces(
        org, session_id, runs, since=since, until=until, after=after, among=among
    )


async def serves_any(rows: SessionRows) -> bool:
    """Whether the caller is served a memory of the session from one of `rows.namespaces`,
    namespaces it reads: a receipt it sees there, every one where it administers the
    namespace and its own elsewhere, kept as `servings` keeps it
    (`receipt_reads.serves_any`). The check serves no receipt, so the scope is loaded as
    one that serves no row (`label_scope.unnoted_scope`). The wait and the read run as
    private work. A wait that fails answers no and notes `servings_unpublished`. A scope
    that cannot be loaded raises."""
    scope = label_scope.without_requested(
        await label_scope.unnoted_scope(rows.org, rows.namespaces)
    )
    judged = await judged_in(rows.org, scope, rows.namespaces)
    with private_work(logs_after=True), op_named():
        try:
            async with _every_row_published(rows.org, judged):
                return await receipt_reads.serves_any(
                    rows, Judged(scope, judged) if judged else None
                )
        except pg_validation.UNPUBLISHED_ERRORS as e:
            why = e.code
    degradations.partial("session", "servings_unpublished", why)
    return False


@asynccontextmanager
async def _every_row_published(org: str, judged: Sequence[str]) -> AsyncIterator[None]:
    """The block's reads, which judge a receipt by every row of its key in the namespaces
    `judged`, start under the Postgres authority once ClickHouse holds every memory row
    committed there and in their shadows, whoever reads it, and refuse while a delivery
    owing one is parked (`pg_validation.admit_review_rows`): a row the caller does not read
    hides its key only once ClickHouse holds it, so a wait for the revisions its label
    scope admits would keep the key's receipts while such a row is in flight. The wait
    runs as private work: whether it waits follows revisions the caller does not read.
    None judged, or on ClickHouse, nothing waits. Raises what the wait raises
    (`pg_validation.UNPUBLISHED_ERRORS`)."""
    sequential = False
    if judged and pg.enabled():
        with private_work(logs_after=True), op_named():
            names = naming.every_key_name(judged)
            sequential = await pg_validation.admit_review_rows(org, names)
    with sequential_reads() if sequential else nullcontext():
        yield


async def judged_in(org: str, scope: LabelScope, namespaces: Iterable[str]) -> list[str]:
    """Of `namespaces`, those where `scope`, the caller's label scope over them, may hide a
    row of the namespace or of its derived shadow, sorted: there a receipt is judged by the
    rows of its key. A namespace is left unjudged where the scope keeps every row by the
    label state it was built from (`label_scope.keeps_every_row`) and, in an org that may
    hold a labelled row, reads each of the shadow's live label sets, read now past the
    scope's cached copy, while the shadow holds no memory row of any other set, such as one
    a user's erasure took (`key_holders.reads_every_memory_set_in`, as private work: each
    shadow once a request, in one batch for each read that finds shadows not yet checked). A
    Postgres read among those that fails judges them all, so the wait before the judged read
    withholds them and says why. Decided by the label state and the sets the shadow's rows
    carry, never by the keys a session was served."""
    names = set(namespaces)
    judged = {ns for ns in names if not label_scope.keeps_every_row(scope, ns)}
    whole = names - judged
    if not whole or not await label_scope.may_hold_labelled_rows(org):
        return sorted(judged)
    with private_work(logs_after=True), op_named():
        try:
            kept = await key_holders.reads_every_memory_set_in(org, whole, scope)
        except pg_validation.UNPUBLISHED_ERRORS:
            kept = set()  # unchecked: judged, and the wait that follows says why
    return sorted(names - kept)


async def servings(rows: SessionRows) -> Servings:
    """The memories the session was served that the caller is served now, in time order,
    and whether there are more than the 5,000 answered: in a namespace where its label
    scope may hide a row (`judged_in`), a memory whose key holds a row hidden from it, or
    no row, is left out before the cut, once ClickHouse holds every memory row Postgres
    committed there (`_every_row_published`); a wait that fails withholds every receipt of
    those namespaces, notes `servings_unpublished` and answers its error
    (`Servings.withheld`).
    The scope is the one the request's receipt is cached under. Where it may hide a row,
    or the org may hold one, the request's store figures are held back
    (`request_work.withhold_store_parts_under`): the statement reads the receipts of
    memories hidden from the caller and tests the rows of their keys."""
    scope = label_scope.without_requested(await label_scope.scope(rows.org, rows.namespaces))
    await request_work.withhold_store_parts_under(rows.org, scope)
    judged = await judged_in(rows.org, scope, rows.namespaces)
    if not judged:
        served, cut = await receipt_reads.session_servings(rows)
        return Servings(served, cut, None)
    try:
        async with _every_row_published(rows.org, judged):
            served, cut = await receipt_reads.session_servings(rows, Judged(scope, judged))
            return Servings(served, cut, None)
    except pg_validation.UNPUBLISHED_ERRORS as e:
        degradations.partial("session", "servings_unpublished", e.code)
        withheld: Exception = e
    left = set(judged)
    unjudged = replace(
        rows,
        namespaces=tuple(ns for ns in rows.namespaces if ns not in left),
        admin=tuple(ns for ns in rows.admin if ns not in left),
    )
    if not unjudged.namespaces:
        return Servings([], False, withheld)
    served, cut = await receipt_reads.session_servings(unjudged)
    return Servings(served, cut, withheld)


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
    (`receipt_reads.judged_served_counts`), once ClickHouse holds every memory row Postgres
    committed there (`_every_row_published`); a wait that fails withholds those
    namespaces' counts and notes `servings_unpublished`. The scope is taken on the request,
    over `readable`. The wait and the second count run as private work, so they count in
    neither the request's statements nor its `Server-Timing`: whether they run follows the
    receipts of the page, those of memories hidden from the caller too. A scope that cannot
    be loaded raises."""
    reads_in = set(readable)
    names = {ns for _, ns, _, _ in counted if ns in reads_in}
    if not names:
        return []
    scope = label_scope.without_requested(await label_scope.scope(org, sorted(readable)))
    judged = await judged_in(org, scope, names)
    left = set(judged)
    kept = [row for row in counted if row[1] in names and row[1] not in left]
    if not judged:
        return kept
    with private_work(logs_after=True), op_named():
        try:
            async with _every_row_published(org, judged):
                return kept + await receipt_reads.judged_served_counts(
                    org, session_ids, Judged(scope, judged), own_subjects=own_subjects, since=since
                )
        except pg_validation.UNPUBLISHED_ERRORS as e:
            why = e.code
    degradations.partial("session", "servings_unpublished", why)
    return kept
