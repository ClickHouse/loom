"""The memory side of namespace.rollback: the version-history reads the plan is made from,
and the writes that apply it (reinstated heads re-emitted through the version-row builder,
removed keys tombstoned, one stub embedding row per touched key for the embedding worker).

A rollback plans and applies the namespace and its derived shadow alike (`names`), each by
its own history within its own retention window: a reinstated version is re-emitted with
every column it carried, its label's entries, items and a person's kept entry included, so
it is read by exactly the readers it was, and nothing of the caller's reads is added to it.
A key whose version then no plan puts back, text an `anonymize` expiry covers under the
key's other name, is planned as a key created since is (`store.rollback_change_rows`). One
that such an expiry covers once the plan read it is left by the apply, and the rollback sent
again plans it so (`_covered_since`).
An answer names a key of a name whose rows the caller may not read, or its hash, only where
the caller's label scope admits its rows (`readable`): the row's label decides who reads it,
not the caller's role on the namespace. A version put back in the shadow under a label that
admits more readers than the head it replaces first loses its links to the turns a capture
stored there (`apply_rollback`), and gets them back when its batch's write lands nothing
(`_links_kept`).

A name whose rows the caller may not read whole (`leaves_out`) is planned as the caller sees
it: the derived shadow always, whose rows are kept by label set, and the namespace itself
when a removal entry the caller does not hold lapsed there. The plan and its checks are
made of such a name's keys the caller sees change, by
their head and their version as of the instant (`change_rows`, `earliest_version`), and its
bound of those whose rows it reads whole (`bounded`); the reads that judge the others run as
private work (`_unseen`). The call writes every key whose head the caller reads: a key whose
version then it does not read is tombstoned under its head's label, as a key created since
is. Of such a name the call writes each key only over the head its plan read, a reinstate as
a remove: a head written since, whatever label it carries, is left as one gone already, and
neither named, checked, reinstated nor removed (`readable`, `_unmoved_reinstated`,
`apply_rollback`). A head written between the apply's read and its write, which the commit
refuses before its admission judges it (`HeadChangedError`, or `SourceDeletedError` for a
delete under a live version), makes the batch read its heads again, which leaves that key
(`_write`, `_Moved`). The keys whose head the caller does not read are written after the
answer, apart and as private work too, page by page to the last, and nothing the call
answers, counts or audits for its caller depends on what is checked or found there
(`roll_back_apart`). Under Postgres the call waits for the publication of what the caller
reads alone, and the pass for the rest (`wait_published`). A scope that hides rows the
caller may read refuses the rollback before any read (`refuse_short_scope`), so every key
the pass writes is one whose head the caller does not read."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

import server.memory.store as store
from server.auth import namespace_labels
from server.core import audit_label, label_scope, leases, naming, pg, request_work, shielded
from server.core.background import TaskSet
from server.core.ch import decision_reads, op_named
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.past_time import record_bound_ns
from server.memory.app import graph_write_marks, labels, suite_holds, webhooks
from server.memory.domain import rollback as svc
from server.memory.domain import suite_gate
from server.memory.domain.delete_marks import carried_trace, set_aside_trace
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, is_sweep_tombstone
from server.memory.domain.labels import label_ids
from server.memory.domain.memory_readers import readers_of
from server.memory.domain.proposal_review import other_name
from server.memory.domain.record_kinds import state_value
from server.memory.domain.refused_rows import RefusedRows
from server.memory.domain.review_policy import holds_fact
from server.memory.domain.suite_gate import Held
from server.memory.domain.webhook_events import EventType
from server.memory.store import apart_turns, key_slices, pg_memory, protection_gate, refusals

log = logging.getLogger(__name__)

_INSERT_BATCH = 500


def names(namespace: str) -> tuple[str, str]:
    """The names a rollback of `namespace` plans and applies: the namespace, then its
    derived shadow."""
    return namespace, naming.shadow_of(namespace)


async def reads_scope(org: str, name: str) -> label_scope.LabelScope:
    """The caller's label scope of the namespace a rollback of `name`, either of its names
    (`names`), reports on, with no version an open publication request lets in: the plan
    reports on the namespace."""
    return label_scope.without_requested(await label_scope.scope(org, [naming.target_of(name)]))


async def leaves_out(org: str, name: str) -> bool:
    """Whether the caller's label scope may leave out rows stored under `name`, one of a
    rollback's names (`LabelScope.leaves_out`): the derived shadow always, and the namespace
    itself when it carries a removal entry the caller does not hold, or the removals could
    not be read. The answer depends on the caller's scope alone."""
    return (await reads_scope(org, name)).leaves_out(name)


async def refuse_short_scope(org: str, namespace: str) -> None:
    """Refuse a rollback, a dry run as an applied one, 503 `label_state_unavailable`, while
    the caller's scope of `namespace` hides rows the caller may read. Either a failure a
    read again may clear left it short (`LabelStateUnavailable`): `removals_unverified`
    (the removals could not be read, or the gate check that holds a lapsed entry could not
    verify), `shadows_unread` (the shadow's label sets, or the grant of a namespace one
    names, could not be read) or `items_unchecked` (a set that carries items was refused
    unchecked). Or it is past a bound that refuses again until the org holds less
    (`LabelSetsPastBound`): `summary_unread` (more removals than `label_removals_max`, the
    one bound a setting raises), `capped` (more label sets in the shadow than one read
    loads, `namespace_labels.SETS_READ_MAX`: past them no term reads a set under the
    Postgres authority, nor one that carries items under ClickHouse) or `items_past_bound`
    (more sets that carry items, of those whose entries the caller holds, than one check
    takes, `label_scope.SHADOW_IDS_BOUND_MAX`, or more item rows than it loads,
    `label_scope.LABEL_ITEM_ROWS_LOADED_MAX`). Under such a scope the plan reads a key
    whose version then is one of those rows as one with no version the caller reads, so it
    would delete a key that a whole read sets back, and a key whose head is one of them
    would be the pass's (`roll_back_apart`), set back to a version the caller may not read.
    Decided before any memory row is read, from the label state alone: rows the caller does
    not read move it only by the label sets they add to a bound's count. The flags of a
    short read are read first, so a scope also past a bound is refused as a resend may pass;
    past a bound the message names the bound and what lifts it. The rollback reads under the
    `admitted` per-item mode with no clamp and for no audience (no census class, no
    `include_per_item`, no content in its answer), so no per-item mode, collection limit or
    audience leaves out a row the caller may read."""
    scope = await reads_scope(org, namespace)
    # Raised before the rollback ran, so a resend is safe though it is not idempotent.
    refused = namespace_labels.short_scope(scope, "nothing was planned or written.")
    if refused is not None:
        raise refused


async def wait_published(org: str, namespace: str, *, documents: bool) -> None:
    """Under Postgres, until ClickHouse holds every memory row the caller reads that the
    namespace and its derived shadow committed, and with `documents` every search document
    too (503 PROJECTION_BEHIND past the wait): a write answers at its commit, the plan reads
    ClickHouse's history, and a reinstated stub takes its resolver mark from the vector row
    it replaces (`store.conflict_marks`). A name the caller reads whole waits at its barrier
    (`pg_validation.admit`); one whose rows it may not read (`leaves_out`) waits for the
    revisions its label scope admits alone, found as private work
    (`pg_validation.admit_readable`), so neither the 503 nor what the request counts depends
    on a revision it does not read. The call waits once: one deadline,
    LOOM_PG_PROJECTION_WAIT_MS from before the waits, bounds both, and the reads that find
    the revisions the caller reads do not count toward it (`admit`'s `scope`). The pass
    waits for the others before it reads them (`_wait_apart`). A revision the caller does
    not read that ClickHouse lacks is not in the plan, but the apply reads each head from
    the authority: at a key the call writes, that head is not the one the plan read, so the
    call leaves the key as gone already (`apply_rollback`)."""
    from server.memory.app.search import pg_validation

    if not pg.enabled():
        return
    owed = pg_memory.SEARCHED if documents else pg_memory.MEMORY_ROW
    scope = await reads_scope(org, namespace)
    await pg_validation.admit(org, list(names(namespace)), owed=owed, scope=scope)


# not a setting: how long a pass waits for the publication of the names it writes before
# its first read (`_wait_apart`), one lease's TTL: it holds the namespace's pass lease while
# it waits, and a shutdown stops the wait as it stops a page (`drain_passes`)
_PUBLISH_WAIT_S = 60.0


async def _wait_apart(org: str, apart: Sequence[str]) -> None:
    """Under Postgres, until ClickHouse holds every memory row and search document `apart`,
    the names whose keys a pass writes, committed: the call waited for the revisions its
    caller reads alone (`wait_published`). No request waits on the pass, so it waits up to
    `_PUBLISH_WAIT_S`, then raises 503 PROJECTION_BEHIND, which ends the pass before its
    first read."""
    from server.memory.app.search import pg_validation

    deadline = time.monotonic() + _PUBLISH_WAIT_S
    await pg_validation.admit(org, list(apart), owed=pg_memory.SEARCHED, deadline=deadline)


async def earliest_version(
    org: str, namespace: str, *, windows: Mapping[str, int | None], now: datetime, ch: Any
) -> int:
    """Oldest version stamp the history retains of the namespace and its derived shadow that
    the caller reads: of a name it reads whole, every version stored under it, and of one
    whose rows it may not read (`leaves_out`), each version its label scope admits, read as
    private work; 0 when none is. A version the caller does not read bounds nothing it is
    told. `windows` (each name's retention window) and `now` are those of `change_rows`: a
    version past its name's window is not read."""
    now_s = int(now.timestamp())
    found = []
    with _history_reads():
        for name in names(namespace):
            window = {"retention_days": windows[name], "now_s": now_s, "ch": ch}
            if await leaves_out(org, name):
                with _unseen():
                    found.append(await store.earliest_readable_version(org, name, **window))
            else:
                found.append(await store.earliest_version_in_namespace(org, name, **window))
    return min((v for v in found if v), default=0)


@contextlib.contextmanager
def _unseen() -> Iterator[None]:
    """Private work under the op's name: a read that judges rows the caller may not read
    (`leaves_out`), and the apply of those rows, count in no `Server-Timing` and leave no
    span or metric, their statements name the op in `system.query_log`, and their records
    are logged once the block ends (`diagnostics.private_work`, `ch.op_named`)."""
    with private_work(logs_after=True), op_named():
        yield


# The table the label terms render on: the one that names a row's writer, so a row of a set
# read on the reader's own rows alone is the caller's when it wrote it.
_TERMS_TABLE = "loom.memory"


async def label_terms(org: str, name: str) -> store.LabelTerms:
    """The caller's label condition over the head and the version as of the instant of a
    change row of `name`, one of a rollback's names (`store.LabelTerms`), with no version an
    open publication request lets in (`reads_scope`)."""
    scope = await reads_scope(org, name)
    params: dict[str, Any] = {}

    def term(alias: str, prefix: str) -> str:
        return label_scope.namespaces_sql(
            scope, params, column="stored_ns", alias=alias, prefix=prefix, table=_TERMS_TABLE
        )

    return store.LabelTerms(term("now", "lh"), term("at", "lv"), params)


def _history_reads() -> contextlib.AbstractContextManager[None]:
    """Under Postgres, from a replica that has what was just published."""
    from server.core.ch import sequential_reads

    return sequential_reads() if pg.enabled() else contextlib.nullcontext()


async def change_rows(
    org: str,
    namespace: str,
    version_at: int,
    *,
    memory_keys: list[str] | None,
    limit: int,
    retention_days: int | None,
    now: datetime,
    ch: Any,
    page: svc.Page | None = None,
) -> list[dict[str, Any]]:
    """Keys whose head differs from their head as of `version_at` (up to `limit + 1`), those
    that take no place in the bound last (`bounded`): the ones the namespace's protection
    keeps from the caller (`plan_rollback` counts them) and those no plan writes.
    `retention_days` is the window in force on `namespace` (the namespace's
    `app.past_time.window_days`, the shadow's own stamped window) and `now` the instant the
    handler tested `as_of` against the namespace's: a version past the window at `now` is
    not read, and a live key whose history it removed is not one of the keys, since the
    plan would read it as written after `version_at` and remove it.

    Of a name whose rows the caller may not read (`leaves_out`), only the keys the caller
    sees change (`label_terms`, `store.LabelTerms`), so the bound, `protected` and the plan
    are those keys'. With `page`, the pass's read (`roll_back_apart`): the keys whose head
    the caller does not read, of that range, in key order. The read runs as private work
    (`_unseen`): it passes over the rows the caller does not read. Of either kind of name
    it is a decision read (`decision_reads`): it names the version each key goes back to.

    A key whose version then no plan puts back (`store.rollback_change_rows`) is removed
    by the call where the caller reads its head, and by the pass where it does not. A
    caller who reads the head and the version then sees the key removed where any other
    is put back, which no count adds to; one who reads the version then alone is told
    what it is told of any key that comes into its reads.

    The read of a name the caller reads whole is counted, and it reads the versions that
    carry the marker under the key's other name, the shadow, whose rows no caller reads
    whole. So the request holds its store figures back before that read where the org may
    hold a labelled row (`request_work.withhold_store_parts_in`), whatever the read finds."""
    guarded = bool(await protection_gate.of(org, namespace, ch=ch))
    terms = await label_terms(org, namespace) if await leaves_out(org, namespace) else None
    if terms is not None and page is not None:
        terms = terms.others()
    if terms is None:
        await request_work.withhold_store_parts_in(org)
    # It decides which version is put back: the one an `anonymize` expiry wrote, where a
    # short read would name a version a read of the past withholds.
    with _history_reads(), decision_reads(), _unseen() if terms else contextlib.nullcontext():
        rows = await store.rollback_change_rows(
            org,
            namespace,
            version_at,
            memory_keys=memory_keys,
            limit=limit,
            retention_days=retention_days,
            now_s=int(now.timestamp()),
            keep_protected=guarded,
            terms=terms,
            page=page,
            ch=ch,
        )
    if guarded and rows and (n := int(rows[0]["protected"])):
        protection_gate.count_skipped("text", n)
    return rows


def bounded(row: Mapping[str, Any]) -> bool:
    """Whether the key of a change row takes a place in a rollback's bound of `max_keys`:
    one the caller sees change. A key the protection keeps, one no plan writes and, of a
    name whose rows the caller may not read (`leaves_out`), one that comes into the caller's
    reads, whose head the caller does not read, which the pass writes or leaves by that
    head, take none, and come after the others."""
    return not (row.get("protected_now") or row.get("settled") or row.get("one_row"))


def left_past(rows: Sequence[Mapping[str, Any]], limit: int) -> bool:
    """Whether `rows`, a change read of up to `limit + 1` (`change_rows`), left a key that
    takes a place in the bound past `limit` (`bounded`): the others come last, so a page
    that reaches one holds every key that does."""
    return len(rows) > limit and bounded(rows[limit])


async def held_by_suite(
    org: str, namespace: str, plan: svc.RollbackPlan, *, ch: Any, apart: bool = False
) -> list[Held]:
    """The keys of `plan` a required regression suite holds, in plan order: each
    reinstated version that would serve text its key does not serve now, with no
    satisfied results for that text at the suite's current revision. Read before the
    first write, so a rollback with a held key writes nothing. A plan that reinstates
    nothing reads no suite; a namespace with no required suite costs the one cover read.
    Only the historical rows and heads of the covered keys are read, a slice at a time.

    Of a name whose rows the caller may not read whole, a key whose head is no longer the
    one the plan read is not judged: the apply leaves it (`apply_rollback`), so what is held
    does not follow that head. The call's check of the shadow compares a row with the
    namespace's head of its key only when the caller reads that head; one it does not read
    counts as serving other text, so the key is held, where the commit would take the row,
    rather than the answer telling the caller what that head serves. The pass's check
    (`apart`) compares every head: what it holds reaches no answer. These reads run as
    private work (`_unseen`), so what a dry run counts does not depend on a head the caller
    does not read. Suites that cannot be read raise 503: a plan that cannot say what is
    held is not answered."""
    if not plan.reinstate:
        return []
    try:
        # A derived shadow's rows are its namespace's, which its suites cover.
        cover = await suite_holds.required_cover(org, naming.target_of(namespace), ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread suite must refuse the plan, not pass it
        log.warning("required-suite read failed for %s/%s: %s", org, namespace, error_summary(e))
        raise BackendUnavailableError(suite_gate.SUITES_UNREAD) from None
    if not cover:
        return []
    covered = [a for a in plan.reinstate if cover.covers(a.memory_key)]
    exact = bool(covered) and await leaves_out(org, namespace)
    reads: Callable[[store.MemoryRow], bool] | None = None
    if exact and not apart:
        scope = await label_scope.scope(org, [naming.target_of(namespace)])
        reads = functools.partial(_admitted, scope)
    # The apply stamps its own time; the stamp is no part of the content the suites judge.
    stamp = naive_utc_now()
    held: list[Held] = []
    with _unseen() if exact else contextlib.nullcontext():
        for start in range(0, len(covered), _INSERT_BATCH):
            reinstated, _ = await _unmoved_reinstated(
                org, namespace, covered[start : start + _INSERT_BATCH], exact=exact, ch=ch
            )
            held += await suite_holds.held_now(
                [_reinstate_row(h, head, stamp) for h, head in reinstated],
                {store.identity_key(head): head for _, head in reinstated},
                ch=ch,
                reads=reads,
            )
    return held


async def readable(
    org: str, name: str, actions: Sequence[svc.RollbackAction], *, ch: Any
) -> list[svc.RollbackAction]:
    """Those of `actions`, moves of `name`, a name whose rows the caller may not read
    (`leaves_out`), as the caller sees them, whose rows the caller's label scope admits: a
    removed key's head, and a reinstated key's head and the version it goes back to, the
    version alone for a key that comes back into its reads (`RollbackPlan.seen`, no version
    it replaces). A key erased since the plan is not one of them, nor one reinstated or
    removed whose head is not the one the plan read (`_planned`), which the apply leaves: a
    head written since may carry a label or a removal the caller does not hold, so such a key
    is counted and never named, whatever that head carries. The reads run as private work
    (`_unseen`): they read the head of a key that comes into the caller's reads, a row it
    does not read, so what a dry run counts does not depend on that row."""
    if not actions:
        return []
    scope = await label_scope.scope(org, [naming.target_of(name)])
    reinstated = [a for a in actions if a.action == "reinstate"]
    returning = {identity(org, name, a) for a in reinstated if not a.version_from}
    removed = [identity(org, name, a) for a in actions if a.action != "reinstate"]
    read: set[store.IdentityKey] = set()
    pairs: list[tuple[store.MemoryRow, store.MemoryRow | None]] = []
    heads: dict[store.IdentityKey, store.MemoryRow] = {}
    with _unseen():
        if reinstated:
            pairs = await _reinstated(org, name, reinstated, ch=ch)
        if removed:
            heads = await store.memory_rows_by_identity_keys(
                removed, ch=ch, sequential=True, include_tombstoned=True
            )
    unmoved = _planned(org, name, actions, exact=True)
    for h, head in pairs:
        key = store.identity_key(h)
        if key in returning:
            if _admitted(scope, h):
                read.add(key)
        elif head is not None and unmoved(head) and _admitted(scope, h, head):
            read.add(key)
    read |= {k for k, head in heads.items() if _admitted(scope, head) and unmoved(head)}
    return [a for a in actions if identity(org, name, a) in read]


async def note_seen(
    org: str,
    name: str,
    plan: svc.RollbackPlan,
    *,
    memory_keys: list[str] | None,
    version_at: int,
    retention_days: int | None,
    now: datetime,
    ch: Any,
) -> None:
    """Note for the request's audit and ledger rows (`audit_label.note`) the row the caller
    reads of each key of `name`, a name whose rows it may not read (`leaves_out`), that
    comes into its reads, which the pass writes unnoted after the answer, as the call's own
    writes note the rows they write: the keys of `plan.seen`, and those counted past the
    read's bound (`RollbackPlan.seen_reinstate`).

    Without names (`memory_keys`) the call's audit row names no key, so a note would only
    mark the request as one that touched a labelled row, which each such key does, since
    every row of the shadow carries a label, and a row of the namespace the caller does not
    read carries a removal: the request is marked (`request_work.note_labelled_row`) and
    nothing is read. With names, the version then of each such key is noted from one read of
    the labels of every such named key when some are past the bound
    (`store.rollback_incoming_labels`, rows the same terms admit, so each is noted), else
    from the versions `plan.seen` names, read by identity and noted when admitted. The reads
    run as private work (`_unseen`), on an applied call alone, whose store parts are
    withheld."""
    if not plan.seen and not plan.seen_reinstate:
        return
    if not memory_keys:
        request_work.note_labelled_row()
        return
    past = plan.seen_reinstate > len(plan.seen)
    wanted = {(a.agent, a.user_id, a.session_id, a.memory_key, a.version_to) for a in plan.seen}
    rows: list[store.MemoryRow] = []
    labels: list[dict[str, Any]] = []
    # The labels read are the ones the request's audit rows are kept under: a decision read,
    # as a short answer would leave a label off them.
    with _history_reads(), decision_reads(), _unseen():
        if past:
            labels = await store.rollback_incoming_labels(
                org,
                name,
                version_at,
                memory_keys=memory_keys,
                terms=await label_terms(org, name),
                retention_days=retention_days,
                now_s=int(now.timestamp()),
                ch=ch,
            )
        elif plan.seen:
            versions = await store.fetch_version_rows(
                org, name, [(a.memory_key, a.version_to) for a in plan.seen], ch=ch
            )
            rows += [
                h
                for h in versions
                if (h.agent, h.user_id, h.session_id, h.memory_key, h.version) in wanted
            ]
    for label in labels:
        audit_label.note({"org": org, "namespace": name, **label})
    scope = await label_scope.scope(org, [naming.target_of(name)])
    for row in rows:
        if _admitted(scope, row):
            audit_label.note(row)


def _admitted(scope: label_scope.LabelScope, *rows: store.MemoryRow | None) -> bool:
    """Whether `scope` admits each of `rows`, none of them missing, as the change read's
    terms do (`_TERMS_TABLE`)."""
    return all(r is not None and label_scope.admits(r, scope, table=_TERMS_TABLE) for r in rows)


def identity(org: str, namespace: str, a: svc.RollbackAction) -> store.IdentityKey:
    """The identity key of the row a move of `namespace` writes, as `Held.identity` names
    it."""
    return org, namespace, a.agent, a.user_id, a.session_id, a.memory_key


def _reinstate_row(
    historical: store.MemoryRow, head: store.MemoryRow, updated_at: datetime
) -> dict[str, Any]:
    """The row that makes `historical` its key's head again, above the key's `head`
    now, a delete included: one whose writer's clock runs ahead does not outrank the
    reinstated version. The suite check and the apply pass both build it here, so the
    check hashes what the apply writes."""
    kept: dict[str, Any] = {}
    if historical.tombstoned_at:
        # A tombstone as it was at T, a sweep's or a delete_version's marker too
        # (the builder drops them from every other version).
        kept = {"expire_reason": historical.expire_reason, "source_trace": historical.source_trace}
    elif historical.memory_type == "decision" and state_value(
        historical.memory_type, historical.tags
    ) != state_value(head.memory_type, head.tags):
        # A decision's set-aside state changes only on a version that says so.
        kept = {"source_trace": set_aside_trace(carried_trace(historical.source_trace))}
    return store.build_memory_version_row(
        historical, version=store.version_over(head), updated_at=updated_at, **kept
    )


@dataclass(frozen=True, slots=True)
class Checked:
    """What `refuse_before_writes` answered: the policy it captured
    (`blacklist_guard.capture_policy`), which the apply pass commits under, the request's
    regex work before the check (`spent`), which charged every reinstated row, and the
    identities of the rows the caller's label scope leaves out (`unread`), which a refusal
    counts and does not name."""

    policy: Mapping[tuple[str, str], int]
    spent: int
    unread: frozenset[tuple[str, ...]] = frozenset()


async def _refuse_swept(batch: Sequence[_Planned], checked: Checked) -> None:
    """Check again the rows a rollback writes over a head a blacklist sweep deleted: the
    sweep's pattern can be newer than the check before the first write, or than the patterns
    this process holds. The regex work goes back to before that check, which charged these
    rows already, and a row that check found unread is counted, not named, as it was."""
    from server.memory.app import blacklist_guard

    if swept := [p.row for p in batch if is_sweep_tombstone(p.head)]:
        blacklist_guard.read_again()
        blacklist_guard.rewind_regex_work(checked.spent)
        refused = blacklist_guard.Blacklisted(RefusedRows(unread=checked.unread))
        await blacklist_guard.enforce_rows(swept, policy=checked.policy, refused=refused)
        refused.refuse()


async def _unswept(
    batch: list[_Planned], checked: Checked
) -> tuple[list[_Planned], list[_Planned]]:
    """`batch` without the rows written over a head a blacklist sweep deleted whose value a
    pattern matches, against the patterns read again, as `_refuse_swept` checks them, with
    no hit counted and nothing refused: rows of keys the caller is not told of. Then the
    rows left out, which the caller counts once the batch landed (`Applied.leave`)."""
    from server.memory.app import blacklist_guard

    swept = [p.row for p in batch if is_sweep_tombstone(p.head)]
    if not swept:
        return batch, []
    blacklist_guard.read_again()
    matched = {
        store.identity_key(row)
        for row in await blacklist_guard.matched_rows(swept, policy=checked.policy)
    }
    return (
        [p for p in batch if store.identity_key(p.row) not in matched],
        [p for p in batch if store.identity_key(p.row) in matched],
    )


async def refuse_before_writes(
    org: str,
    plans: Sequence[tuple[str, svc.RollbackPlan]],
    *,
    applied_at: datetime,
    ch: Any,
) -> Checked:
    """Check every slice of the rows `plans` reinstate, each plan by its name, before any
    write, retaining only one slice's full rows and the identities of the refused ones and
    of the rows the caller's label scope leaves out, and refuse the rollback when a
    blacklist entry or a forget refuses one: a refused row the caller may not read is
    counted and not named (`RefusedRows.unread`). Returns the policy it captured, which the
    apply pass commits under while it reads current heads afresh, with the regex work before
    the check and those unread identities (`Checked`). Of a name whose rows the caller may
    not read whole, a key whose head is no longer the one the plan read is not checked: the
    apply leaves it (`apply_rollback`), so neither the refusal nor what it names depends on
    that head."""
    from server.memory.app import blacklist_guard

    spent = blacklist_guard.regex_work_spent()
    reinstating = any(plan.reinstate for _, plan in plans)
    policy = await blacklist_guard.capture_policy(org) if reinstating else {}
    # The identities a refusal counts and does not name, which both refusals read.
    unread: set[tuple[str, ...]] = set()
    blacklisted = blacklist_guard.Blacklisted(RefusedRows(unread=unread))
    forgotten = RefusedRows(unread=unread)
    for namespace, plan in plans:
        exact = bool(plan.reinstate) and await leaves_out(org, namespace)
        scope = await label_scope.scope(org, [naming.target_of(namespace)]) if exact else None
        for start in range(0, len(plan.reinstate), _INSERT_BATCH):
            pairs, _ = await _unmoved_reinstated(
                org, namespace, plan.reinstate[start : start + _INSERT_BATCH], exact=exact, ch=ch
            )
            if scope is not None:
                unread |= {
                    store.identity_key(h) for h, head in pairs if not _admitted(scope, h, head)
                }
            # The rows the apply writes, so the refusal ledger reads what its fence reads,
            # in the plan's order, which the refusal lists them in.
            rows = [_reinstate_row(historical, head, applied_at) for historical, head in pairs]
            await blacklist_guard.enforce_rows(rows, policy=policy, refused=blacklisted)
            _, gone = await refusals.without_forgotten(ch, rows, rows)
            for row in gone:
                forgotten.add(row)
    blacklisted.refuse()
    if forgotten.total:
        raise forgotten.forgotten()
    return Checked(policy, spent, frozenset(unread))


async def apply_rollback(
    org: str,
    namespace: str,
    plan: svc.RollbackPlan,
    *,
    applied_at: datetime,
    ch: Any,
    applied: Applied,
    checked: Checked,
    apart: bool = False,
) -> None:
    """Re-insert reinstated heads and tombstone removed ones, a batch at a time over the
    heads read just before it (`_write`), with a stub embedding row per touched key for the
    worker to drain. A row that is not embedded ('high', or a non-searchable type) gets no
    stub: its excerpt would carry the value into search. Counts in `applied` what landed,
    batch by batch: a key erased since the plan is not reinstated, one protected since stays
    (`protection_gate.rejudged`), one whose head an `anonymize` expiry wrote since is left
    as that head (`_anonymized_since`, counted in `Applied.reinstate_moved`), and so is one
    that an expiry the plan did not read covers under either of its names (`_covered_since`,
    counted there too), and in a name the caller reads whole, one deleted since is not
    removed again but is reinstated, unless the deletion refuses the text. `checked` is what
    `refuse_before_writes` answered for a check of this plan beside the others of one
    rollback, so a refusal comes before any of them writes. A rollback otherwise lands on
    its key's head, a deleted one included. A version put back in the derived shadow over a
    deleted head, a head of another id, or a live head under a label that leaves out an
    entry, a removal or an item of the head's (`labels.landings_wider`, as private work),
    has its id's links to the turns stored there retired before its batch is written, where
    a retirement that fails stops the rollback with the batch unwritten, and again once the
    batch's write was sent (`labels.links_retired`): a capture stored those turns beside a
    later version, under the label that version carried. A batch whose write lands nothing
    gives back the links of each head it would have written over (`_links_kept`).

    In the pass (`apart`, the keys the caller is not told of, `roll_back_apart`), and in
    the call of a name whose rows the caller may not read whole (`leaves_out`), each move is
    exact: a key whose head is no longer the one the plan read (`version_from`), compared
    with the head the batch reads from the authority, is left, counted as one gone already
    (`Applied.reinstate_moved`, the handler's count of removes), since that head may carry a
    label or a removal the caller does not hold, which the row written over it would carry
    too; and the write checks those heads again, under the fences on ClickHouse as the
    Postgres commit does: a head written between a batch's read and its write makes the
    batch read its heads again, which leaves that key (`_Moved`). In the pass, a row written
    over a head a blacklist sweep deleted that a pattern matches is left out without a hit or
    a refusal (`_unswept`). Nothing is logged here: the handler logs the counts it answers,
    once."""
    from server.embedding import get_embedder
    from server.memory.domain.excerpt import build_excerpt
    from server.memory.domain.memory_types import is_embedded
    from server.memory.domain.trust import attests

    embedder = get_embedder()
    exact = apart or await leaves_out(org, namespace)
    shadow = naming.is_shadow(namespace)
    # Empty: the insert gives it the width its coded column takes.
    stub_vector: list[float] = []

    def _stub(
        row: store.MemoryRow,
        *,
        version: int,
        tombstoned_at: datetime | None,
        conflict_checked_at: datetime | None = None,
    ) -> dict[str, Any]:
        serialized = row.value if isinstance(row.value, str) else json.dumps(row.value, default=str)
        return store.build_embedding_row(
            org=row.org,
            namespace=row.namespace,
            agent=row.agent,
            user_id=row.user_id,
            session_id=row.session_id,
            run_id=row.run_id,
            memory_key=row.memory_key,
            memory_type=row.memory_type,
            scope="private",
            content_excerpt=build_excerpt(serialized, memory_key=row.memory_key),
            content_sha256=row.content_sha256,
            embedding_model=embedder.model_name,
            embedding_dim=0,
            embedding=stub_vector,
            tombstoned_at=tombstoned_at,
            created_at=applied_at,
            # The new memory row's version, so a concurrent high write's fence outranks it.
            version=version,
            tags=list(row.tags),
            entities=list(row.entities),
            status=row.status,
            confidence=row.confidence,
            temporal_anchor=row.temporal_anchor,
            temporal_confidence=row.temporal_confidence,
            valid_at=row.valid_at,
            valid_to=row.valid_to,
            invalid_at=row.invalid_at,
            reinforcement_count=row.reinforcement_count,
            last_reinforced_at=row.last_reinforced_at,
            mentioned_at=row.mentioned_at,
            source_resource_id=row.source_resource_id,
            source_class=row.source_class,
            expires_at=row.expires_at,
            files=list(row.files),
            concepts=list(row.concepts),
            # The reinstated version's attestation, if it still binds its content.
            verified=int(attests(row.verified_by, row.verified_sha256, row.content_sha256)),
            conflict_checked_at=conflict_checked_at,
            **label_scope.carried(row, label_scope.DEPENDENT_COLUMNS),
            readers=readers_of(row),
        )

    async def reinstate(part: list[svc.RollbackAction], other: Callable[[Any], bool]) -> None:
        """The historical row of each key becomes its head again, but for one that would be
        served in place of a protected memory its key holds under the other name (`other`)."""
        leaves = await protection_gate.skipper(org, namespace, "text", ch=ch)
        batch: list[_Planned] = []
        # Without the keys erased since the plan: a rollback never brings one back.
        found, moved = await _unmoved_reinstated(org, namespace, part, exact=exact, ch=ch)
        reinstated: list[tuple[store.MemoryRow, store.MemoryRow]] = []
        kept: list[tuple[store.MemoryRow, store.MemoryRow]] = []
        for h, head in found:
            protected = leaves(head) or (holds_fact(h) and other(head))
            (kept if protected else reinstated).append((h, head))
        # The stub replaces its key's live vector row, and the fill keeps the stub's
        # resolver mark: a reinstated text that row holds keeps the row's mark, owed or
        # judged. Another text's mark does not apply to it.
        marks = await store.conflict_marks(
            [store.identity_key(h) for h, _ in reinstated if not h.tombstoned_at],
            model=embedder.model_name,
            ch=ch,
        )
        for h, head in reinstated:
            row = _reinstate_row(h, head, applied_at)
            new_version = int(row["version"])
            # A version the authority holds redacted serves no search document.
            embedded = is_embedded(h.memory_type, h.sensitivity) and h.redacted_at is None
            held, mark = marks.get(store.identity_key(h), ("", None))
            stub = (
                _stub(
                    h,
                    version=new_version,
                    tombstoned_at=h.tombstoned_at,
                    conflict_checked_at=mark if held == h.content_sha256 else None,
                )
                if embedded
                else None
            )
            source = None if h.redacted_at else (str(h.memory_id), h.version)
            batch.append(_Planned(row, head, _reinstate_event(h, head), stub, source))
        swept: list[_Planned] = []
        if apart:
            batch, swept = await _unswept(batch, checked)
        else:
            await _refuse_swept(batch, checked)
        # A version put back in the shadow under a label that leaves out an entry, a removal
        # or an item of the live head it replaces would serve the turns the head's links
        # name to readers they were not read for (`labels.links_retired`), until the batch's
        # write lands nothing (`_links_kept`). A deleted head keeps none: it serves no reader,
        # and one an older build stored may read them wider. The judgement reads the items of
        # label sets the caller's labels may leave out, so it is private work.
        wider: list[dict[str, Any]] = []
        if shadow:
            with labels.privately(True):
                judged = await labels.landings_wider([(p.head, p.row) for p in batch], ch=ch)
            wider = [p.row for p, w in zip(batch, judged, strict=True) if w]
        async with _links_kept(org, namespace, batch, wider, ch=ch) as landing:
            await _write(
                batch,
                ch=ch,
                landed=_landed(applied, batch, applied.add_reinstated),
                policy=checked.policy,
                exact=exact,
                on_send=landing.send,
                on_commit=landing.confirm,
            )
        # Counted once the batch landed: a commit refused runs it again from its read.
        applied.reinstate_moved += moved
        applied.reinstate_protected += len(kept)
        applied.noted(*(row for pair in kept for row in pair))
        applied.leave(*((p.row, p.head) for p in swept))

    # A batch refused as `_Moved` runs again from its read, which leaves the moved key
    # (`_planned`), within the same LOOM_PG_ADMISSION_ROUNDS as a row protected since.
    for i in range(0, len(plan.reinstate), _INSERT_BATCH):
        await protection_gate.rejudged_apart(
            functools.partial(reinstate, plan.reinstate[i : i + _INSERT_BATCH]),
            ch=ch,
            again=(_Moved,),
        )
    for i in range(0, len(plan.remove), _INSERT_BATCH):
        await protection_gate.rejudged(
            functools.partial(
                _remove,
                org,
                namespace,
                plan.remove[i : i + _INSERT_BATCH],
                applied_at=applied_at,
                applied=applied,
                stub=_stub,
                exact=exact,
                ch=ch,
            ),
            again=(_Moved,),
        )


class _Moved(Exception):
    """An exact batch refused before any of it landed, with a head of its keys moved since
    the batch read it (`_write`). Its read again leaves that key, so no row is written over
    the moved head and no refusal depends on it, whatever it carries."""


def _planned(
    org: str, namespace: str, part: Sequence[svc.RollbackAction], *, exact: bool
) -> Callable[[store.MemoryRow], bool]:
    """Whether a head read for `part` is the one the plan read, with `exact`; every head
    without."""
    read = {identity(org, namespace, a): a.version_from for a in part}
    return lambda head: not exact or read.get(store.identity_key(head)) == head.version


def _landed(
    applied: Applied, batch: list[_Planned], add: Callable[[int], None]
) -> Callable[[int], None]:
    """`add`, which counts a batch that landed, noting each row's label and its head's."""

    def count(n: int) -> None:
        add(n)
        applied.noted(*(row for p in batch for row in (p.row, p.head)))

    return count


@contextlib.asynccontextmanager
async def _links_kept(
    org: str,
    shadow: str,
    batch: Sequence[_Planned],
    wider: Sequence[Mapping[str, Any]],
    *,
    ch: Any,
) -> AsyncIterator[labels.Landing]:
    """`labels.links_retired` around the write of `batch` in `shadow`, which retires the
    links of the ids of its rows `wider`, and gives those links back when the write raised
    with nothing landed: on ClickHouse, refused before its insert was sent, and under
    Postgres, a commit refused with no answer lost (the `Landing` not sent). The batch's
    heads then stand as they were, each serving its id's links (`_links_back`). A write
    cancelled keeps its links retired: no restoration starts. A restoration started runs to
    its end (`shielded.to_its_end`), its recheck too, however often the batch is cancelled
    meanwhile, and the cancellation goes up once it is done: each link it may have written
    is rechecked, or retired again, and one its insert may still land is recorded for the
    repair too (`_links_back`). A restoration that fails is logged, and the write's own
    error goes up: the round that judges the batch again (`protection_gate.rejudged`) and a
    refusal's held rows read it. The restoration depends on the labels of versions the
    request may not be served, so it runs as private work (`labels.privately`), which its
    task starts in."""
    landing: labels.Landing | None = None
    try:
        async with labels.links_retired(wider, op="namespace.rollback", ch=ch) as landing:
            yield landing
    except Exception:
        if landing is not None and landing.retired and not landing.sent:
            try:
                with labels.privately(True):
                    await shielded.to_its_end(
                        _links_back(org, shadow, batch, landing.retired, ch=ch),
                        name="namespace.rollback links back",
                    )
            except Exception as lost:  # noqa: BLE001 — the write's own refusal must reach the caller
                log.warning(
                    "namespace.rollback: the restoration of a refused batch's links failed: %s",
                    error_summary(lost),
                )
        raise


async def _links_back(
    org: str,
    shadow: str,
    batch: Sequence[_Planned],
    retired: Sequence[Mapping[str, Any]],
    *,
    ch: Any,
) -> None:
    """The links of `retired`, tombstones a batch's retirement wrote, made live again where
    the batch's write landed nothing (`apart_turns.restore_turn_links`, which writes none
    under an erasure of the org other than a session's): those of each live head the batch
    read whose id a tombstone names under its key. A memory put back over a head of another
    id, or over a deleted one, keeps its own retired: no head served them. The links written
    are then judged as a capture's are (`evidence.unlink_moved`, at the authority): a head
    written since that does not stand for the version read, such as a version under a label
    admitting more readers, or a memory deleted or erased since, has them retired again, and
    a writer's second retirement sees them (`labels.links_retired`). A restoration or
    recheck that fails leaves no link known to stand, so the links to the turns it names are
    retired again (`labels.retire_landed_rows`, `only` those turns: a capture's link to
    another turn, of a head that stands, stays), and its error goes up. An insert sent and
    not answered may land after that retirement reads, so it is recorded for the repair as
    well, as a write not confirmed in is: past `LINKS_RETIRE_MARGIN_S` the repair retires
    every link of the ids written by its bound, so a capture's link to another turn, written
    after the batch's first retirement and by the margin past the record, is retired too. A
    retirement that fails is recorded the same way. A read that fails has sent nothing, and
    a recheck that fails follows an insert that answered: both take the retirement alone."""
    from server.memory.app.evidence import unlink_moved

    heads = {str(p.head.memory_id): p.head for p in batch if p.head.tombstoned_at is None}
    back = [
        r
        for r in retired
        if (head := heads.get(str(r["memory_id"]))) is not None
        and head.memory_key == r["memory_key"]
    ]
    if not back:
        return
    read = {mid: heads[mid] for mid in sorted({str(r["memory_id"]) for r in back})}
    turns = {str(r["evidence_id"]) for r in back}
    linked = {mid: (h.memory_key, h.version, label_ids(h)) for mid, h in read.items()}
    rows = [
        {
            "org": org,
            "namespace": shadow,
            "memory_key": h.memory_key,
            "memory_id": mid,
            "agent": h.agent,
            "user_id": h.user_id,
        }
        for mid, h in read.items()
    ]
    restored = labels.Landing()
    try:
        if await apart_turns.restore_turn_links(org, shadow, back, on_send=restored.send, ch=ch):
            restored.confirm()
            await unlink_moved(org, shadow, linked, turns, ch=ch)
    except Exception:
        # Confirmed: no row can land later, the insert having answered or never been sent.
        await labels.retire_landed_rows(
            rows,
            op="namespace.rollback",
            confirmed=restored.confirmed or not restored.sent,
            only=turns,
            ch=ch,
        )
        raise


async def _remove(
    org: str,
    namespace: str,
    part: list[svc.RollbackAction],
    *,
    applied_at: datetime,
    applied: Applied,
    stub: Callable[..., dict[str, Any]],
    exact: bool,
    ch: Any,
) -> None:
    """Each key of `part` is tombstoned (`apply_rollback`), with its `stub` embedding row
    when it is embedded: a key born after `as_of`, and of a name whose rows the caller may
    not read whole (`leaves_out`) also one that goes out of the caller's reads or, in the
    pass, one whose version then is a delete the caller reads. With `exact`, a head other
    than the one the plan read is left, as one gone already, and the write checks the heads
    it read again."""
    from server.memory.domain.memory_types import is_embedded

    leaves = await protection_gate.skipper(org, namespace, "delete", ch=ch)
    # Their live heads now, read current as the reinstated ones are; one gone is left.
    unmoved = _planned(org, namespace, part, exact=exact)
    heads = {
        k: head
        for k, head in (
            await store.memory_rows_by_identity_keys(
                [identity(org, namespace, a) for a in part], ch=ch, sequential=True
            )
        ).items()
        if unmoved(head)
    }
    batch: list[_Planned] = []
    kept: list[store.MemoryRow] = []
    for head in heads.values():
        if leaves(head):
            kept.append(head)
            continue
        new_version = store.version_over(head)
        row = store.build_memory_version_row(
            head, version=new_version, tombstoned_at=applied_at, updated_at=applied_at
        )
        embedded = is_embedded(head.memory_type, head.sensitivity)
        tombstone = stub(head, version=new_version, tombstoned_at=applied_at) if embedded else None
        batch.append(_Planned(row, head, "memory.tombstoned", tombstone))
    await _write(batch, ch=ch, landed=_landed(applied, batch, applied.add_removed), exact=exact)
    applied.remove_protected += len(kept)
    applied.noted(*kept)


@dataclass
class Applied:
    """The keys a rollback reinstated and removed so far, those of each part of the plan it
    left because they turned protected since, the keys to reinstate it left because
    their head was written since the plan (`reinstate_moved`: with an exact apply, and
    with any a head an `anonymize` expiry wrote, `_anonymized_since`, and a key
    `_covered_since` names), and,
    of a pass (`roll_back_apart`), those a check left as they were (`left`). With
    `labels`, also the label entry of each row written, left or kept protected and of
    each head it was written over or left on, once each (`audit_label.label_of`): those
    its audit row carries."""

    reinstated: int = 0
    removed: int = 0
    reinstate_protected: int = 0
    remove_protected: int = 0
    reinstate_moved: int = 0
    left: int = 0
    labels: list[dict[str, Any]] | None = None

    def add_reinstated(self, n: int) -> None:
        self.reinstated += n

    def add_removed(self, n: int) -> None:
        self.removed += n

    def noted(self, *rows: object) -> None:
        """Keep the label entry of each of `rows` that has one, with `labels`."""
        if self.labels is None:
            return
        for row in rows:
            label = audit_label.label_of(row)
            if label is not None and label not in self.labels:
                self.labels.append(label)

    def leave(self, *keys: tuple[object, object]) -> None:
        """Count the keys a check left, each as (the row it would have written, its head),
        and keep their labels."""
        self.left += len(keys)
        self.noted(*(row for key in keys for row in key))


@dataclass(frozen=True, slots=True)
class _Planned:
    """One key's rollback write: the row, the head it is written over, its webhook event
    and its search stub (None for a row that is not embedded, or is held redacted)."""

    row: dict[str, Any]
    head: store.MemoryRow
    event: EventType
    stub: dict[str, Any] | None
    # The revision reinstated, (memory_id, version), when it held its text as read: a
    # redaction of it since refuses the commit.
    source: tuple[str, int] | None = None


async def _write(
    batch: list[_Planned],
    *,
    ch: Any,
    landed: Callable[[int], None],
    policy: Mapping[tuple[str, str], int] | None = None,
    exact: bool,
    on_send: Callable[[], None] | None = None,
    on_commit: Callable[[], None] | None = None,
) -> None:
    """Commit the batch over its heads; `landed` counts and announces it, `_follow_ups`
    retires and fences (ClickHouse) and inserts its stubs; under Postgres the publish
    retires the vectors and sends the live keys' stubs, and `fenced_once_committed`
    fences the batch's 'high' rows. `on_send` runs right before the batch's insert or commit
    is sent, and `on_commit` once the batch is in.

    A head moved since the batch read it refuses the commit: first, on both authorities, a
    live row over a head deleted since with `SourceDeletedError`; then under Postgres any
    other moved head with `HeadChangedError`, and on ClickHouse with `exact`, or without it
    for a head that has or had a capture timer, as the insert checks those heads again
    under its fences (`store.insert_versions_over_heads`). `exact` is set for a batch whose
    head written since may carry a label or a removal the caller does not hold
    (`apply_rollback`). Its heads are compared before the admission (`heads_first`), so a
    moved head is `HeadChangedError` whatever a review rule, a protection or a required
    suite would make of it, and the statements the write sends do not depend on what that
    head holds; one raised before any of the batch landed is `_Moved`.
    `protection_gate.rejudged` runs the batch again from a fresh read on `_Moved` and on
    `SourceDeletedError`. Under Postgres a change of the organisation's blacklist or grants
    while the batch is written answers its 503 at once."""
    from server.memory.app.high_fence import fence_high, fenced_once_committed

    unembedded = [p.row for p in batch if p.stub is None]
    # Each key's live stub, or None: a reinstated live row owes its document until it lands.
    live = [
        p.stub if p.stub is not None and p.stub["tombstoned_at"] is None else None for p in batch
    ]
    stubs = [p.stub for p in batch if p.stub is not None]
    documents: list[dict[str, Any]] = []
    if pg.enabled():
        # A live key's stub goes after its row, in the send that settles the document the
        # row owes: inserted before, the embedding worker would judge it by ClickHouse's
        # old head. A tombstone's owes none, and goes in with the follow-ups.
        documents = [s for s in live if s is not None]
        stubs = [s for s in stubs if s["tombstoned_at"] is not None]
    fence = [
        (store.identity_key(r), int(r["version"])) for r in unembedded if r["sensitivity"] == "high"
    ]

    async def _announce() -> None:
        landed(len(batch))
        await webhooks.announce([(p.event, p.row) for p in batch])

    async def _follow_ups() -> None:
        # The retirements and fences first: a failed stub insert leaves no 'high' key served.
        if not pg.enabled():
            retire = [(store.identity_key(r), int(r["version"])) for r in unembedded]
            try:
                await store.retire_vectors_for_keys(retire, ch=ch)
            finally:  # at the same version, the later insert wins the tie
                await fence_high(fence, ch=ch)
        if stubs:
            await store.insert_embedding_rows(stubs, ch=ch)

    async with fenced_once_committed(lambda: fence, op="namespace.rollback", ch=ch) as answer:

        def committed() -> None:
            answer.mark_committed()
            if on_commit is not None:
                on_commit()

        try:
            await store.insert_versions_over_heads(
                [p.row for p in batch],
                [p.head for p in batch],
                ch=ch,
                then=_follow_ups,
                landed=_announce,
                documented=[s is not None for s in live],
                documents=documents,
                sources=[p.source for p in batch if p.source is not None],
                policy=policy,
                on_send=on_send,
                on_commit=committed,
                exact=exact,
                heads_first=exact,
                # A hypothesis row brought back holds its old version's status tags.
                reinstates=True,
            )
        except pg_memory.HeadChangedError as e:
            if exact and not answer.committed:
                raise _Moved from e
            raise
        # Each row holds the pairs of the value it went back to.
        graph_write_marks.note_rows(p.row for p in batch)


async def _reinstated(
    org: str, namespace: str, actions: list[svc.RollbackAction], *, ch: Any
) -> list[tuple[store.MemoryRow, store.MemoryRow | None]]:
    """The historical rows `actions` reinstate, each with its key's head now, a delete
    included."""
    wanted = {(a.agent, a.user_id, a.session_id, a.memory_key, a.version_to) for a in actions}
    pairs = [(a.memory_key, a.version_to) for a in actions]
    historical = [
        h
        for h in await store.fetch_version_rows(org, namespace, pairs, ch=ch)
        if (h.agent, h.user_id, h.session_id, h.memory_key, h.version) in wanted
    ]
    if pg.enabled():
        # As the authority holds them: a redaction scrubs Postgres before ClickHouse's
        # copies, and an erasure removes them.
        held = await pg_memory.revisions_at(org, namespace, historical)
        historical = [
            held[k]
            for h in historical
            if (k := (str(h.memory_id), h.version)) in held
            and store.identity_key(held[k]) == store.identity_key(h)
        ]
    # They decide what is put back over what, and whose links are retired.
    with decision_reads():
        heads = await store.memory_rows_by_identity_keys(
            [store.identity_key(h) for h in historical],
            ch=ch,
            sequential=True,
            include_tombstoned=True,
        )
    return [(h, heads.get(store.identity_key(h))) for h in historical]


async def _unmoved_reinstated(
    org: str, namespace: str, actions: list[svc.RollbackAction], *, exact: bool, ch: Any
) -> tuple[list[tuple[store.MemoryRow, store.MemoryRow]], int]:
    """`_reinstated` as the suite hold, the checks before any write and the apply read it:
    the historical rows whose key has a head now, each with that head, in the order of
    `actions`, which a refusal lists its rows in, without a key whose head an `anonymize`
    expiry wrote since the plan (`_anonymized_since`), without one `_covered_since` names,
    and with `exact` without a key whose head is no longer the one the plan read
    (`_planned`), which the apply leaves; and how many such keys it left out. The version
    read answers in its own order. A key erased since the plan has no head."""
    place = {(a.agent, a.user_id, a.session_id, a.memory_key): i for i, a in enumerate(actions)}
    unmoved = _planned(org, namespace, actions, exact=exact)
    pairs = [
        (h, head)
        for h, head in await _reinstated(org, namespace, actions, ch=ch)
        if head is not None
    ]
    kept = [pair for pair in pairs if unmoved(pair[1]) and not _anonymized_since(*pair)]
    covered = await _covered_since(org, namespace, [h for h, _ in kept], ch=ch)
    found = sorted(
        (pair for pair in kept if store.identity_key(pair[0]) not in covered),
        key=lambda pair: place[
            pair[0].agent, pair[0].user_id, pair[0].session_id, pair[0].memory_key
        ],
    )
    return found, len(pairs) - len(found)


def _marked(row: store.MemoryRow) -> bool:
    """Whether `row` carries an `anonymize` expiry's marker."""
    return row.redaction_reason.startswith(ANONYMIZED_REASON)


def _by_an_expiry(row: store.MemoryRow) -> bool:
    """Whether `row`, a live version that carries an `anonymize` expiry's marker above the
    oldest such version of its key under its name, is one an expiry wrote, as the history
    tells it (`store.Anonymized`): its stamp is not older than its last edit, both to the
    second. A version this rollback put back is an edit made after the stamp it carries."""
    stamped, edited = as_aware_utc(row.redacted_at), as_aware_utc(row.updated_at)
    if stamped is None or edited is None:
        return True
    return int(stamped.timestamp()) >= int(edited.timestamp())


def _wrote_under(there: store.Anonymized | None, head: store.MemoryRow | None) -> int | None:
    """The newest version an `anonymize` expiry wrote of a key under one name, None for
    none: what the history holds (`there`), or the name's `head` at the authority where
    the history does not hold it yet, a live version that carries the marker above every
    one the history holds: the key's first, or one an expiry wrote (`_by_an_expiry`)."""
    if head is None or head.tombstoned_at is not None or not _marked(head):
        return None if there is None else there.wrote
    if there is None or (head.version > there.newest and _by_an_expiry(head)):
        return head.version
    return there.wrote


def _anonymized_since(historical: store.MemoryRow, head: store.MemoryRow) -> bool:
    """Whether `head` is a version above `historical` that carries an `anonymize` expiry's
    marker: the plan names that version as its key's version then
    (`store.rollback_change_rows`), so an expiry wrote it after the plan read the key. The
    apply leaves the key, in a name the caller reads whole too, and the rollback sent again
    plans it by that head."""
    return head.version > historical.version and _marked(head)


async def _covered_since(
    org: str, namespace: str, historical: Sequence[store.MemoryRow], *, ch: Any
) -> set[store.IdentityKey]:
    """The keys of `historical`, rows of `namespace` a plan puts back, that an `anonymize`
    expiry the plan did not read covers (`store.rollback_change_rows`): the apply leaves
    each, and the rollback sent again plans it by what the expiry wrote. The history of
    each key is read under both of its names (`store.anonymized_through`), as the plan
    read it, since a value written over an expiry's version hides that version from a
    read of the head: a key is covered by a live version that carries the marker above
    the historical row under its own name, and a live version without the marker by a
    version an expiry wrote at or above it under the key's other name
    (`store.Anonymized`). A version this rollback put back under the other name is a copy
    of one and covers nothing more.
    Under Postgres that read is of ClickHouse's history, from a replica that has what
    was published (`_history_reads`), so the head of the key's other name is read at the
    authority too, as the key's own head is: an expiry's version committed there is that
    name's head before it is published (`_wrote_under`). These reads run as private work
    (`_unseen`): one of a key's two names is the shadow, whose versions they read
    whatever their label, so no statement the request counts reads them. The answer does
    count a key left here, whoever the caller is (`Applied.reinstate_moved`): a planned
    reinstate that does not land falls in one of its counters.

    An expiry under the key's other name that lands after these reads is not seen, as no
    fence of the batch's write holds that name's head: the planned version is written."""
    if not historical:
        return set()
    # The versions an expiry under the key's other name covers: live, without the marker.
    texts = {
        store.identity_key(h) for h in historical if h.tombstoned_at is None and not _marked(h)
    }
    with decision_reads(), _unseen():
        heads = await store.memory_rows_by_identity_keys(
            [other_name(key) for key in texts], ch=ch, sequential=True, include_tombstoned=True
        )
        with _history_reads():
            marked = await store.anonymized_through(
                org, namespace, [store.identity_key(h)[2:] for h in historical], ch=ch
            )
    covered: set[store.IdentityKey] = set()
    for h in historical:
        key = store.identity_key(h)
        own = marked.get(key[1:])
        # The newest version an expiry wrote under the key's other name.
        wrote = None
        if key in texts:
            other = other_name(key)
            wrote = _wrote_under(marked.get(other[1:]), heads.get(other))
        if (own is not None and own.newest > h.version) or (
            wrote is not None and wrote >= h.version
        ):
            covered.add(key)
    return covered


def _reinstate_event(historical: store.MemoryRow, head: store.MemoryRow) -> EventType:
    """What reinstating `historical` over the key's `head` is to a webhook: back to a
    tombstone, a revival of a key deleted now, or a revision."""
    if historical.tombstoned_at:
        return "memory.tombstoned"
    return "memory.restored" if head.tombstoned_at else "memory.revised"


# The name of the task that rolls back the keys whose head the caller does not read
# (`roll_back_apart`).
APART_TASK = "namespace.rollback.apart"
# The heads of a name a page of such a pass spans, and the most change rows it takes, as
# many as one call's bound by default; they are written `_INSERT_BATCH` at a time. Each page
# reads the rows of its range of keys alone (`svc.Page`), so a pass reads each row of the
# name once.
_PAGE = 5000
# The lease a pass holds on its namespace for its run, so one pass of a namespace runs at
# a time across every replica (`_one_pass`).
_LEASE_PREFIX: Final = "namespace-rollback-pass:"
# not a setting: renewed every sixth of it while the pass runs, so a replica that dies
# frees the namespace this long after
_LEASE_TTL_S = 60.0
# The mark of the newest call that named no key whose pass of a namespace was spawned
# (`_newest`): a lease row no pass renews, taken as such a pass is spawned, read as any
# other pass is spawned and before each page any pass writes (`_overtaken`), whose holder
# starts with the instant of that call's heads (`record_bound_ns`).
_MARK_PREFIX: Final = "namespace-rollback-newest:"
# not a setting: the mark expires at once and stays readable until the keeper sweep
# deletes it an hour later
_MARK_TTL_S = 1.0
# not a setting: a pass waits this long for a mark taken just before to expire
_MARK_WAIT_S = 3.0
# not a setting: the first and the longest pause before a pass asks a lease store that did
# not answer again
_RETRY_S = (1.0, 60.0)
# The passes still running, which a shutdown drains (`drain_passes`), each with the org,
# the namespace and the instant it rolls back to.
_PASSES = TaskSet()
_ROLLING: dict[asyncio.Task[None], tuple[str, str, str]] = {}
# How long a pass a drain stops gets to log and to write its audit row.
# not a setting: one shutdown step's cleanup
_CLEANUP_S = 1.0


def roll_back_apart(
    org: str,
    namespace: str,
    version_at: int,
    *,
    as_of: datetime,
    memory_keys: list[str] | None,
    windows: Mapping[str, int | None],
    now: datetime,
    applied_at: datetime,
    actor: str,
    apart: Sequence[str],
    whole: bool,
    ch: Any,
) -> None:
    """Once the call answered, roll back the keys whose head the caller's label scope leaves
    out of each name of `apart`, the names of `namespace` whose rows the caller may not read
    whole (`leaves_out`), each by that name's own history within its own retention window
    (`windows`), those that come into the caller's reads among them, as their heads stood
    when the call was made (`now`). It first waits for the publication of every revision of
    those names (`_wait_apart`), which the call did not wait for. A key whose head the
    caller reads is the call's, its version then read or not (`svc.plan_rollback`). The
    pass reads each name a range of `_PAGE` heads' keys at a time in key order, each
    range's rows once, to the last key. One pass of a namespace
    runs at a time on every replica. The pass of a call that named no key, `whole`, takes
    the namespace's mark as it is spawned; any pass writes nothing when the pass of a later
    such call was spawned first (`_one_pass`), and a running pass reads the mark before each
    page and stops when one took it (`_overtaken`). A pass leaves every head written since
    its call, an earlier call's pass's write too, so what an earlier call's pass wrote
    between a later call's instant and the take of the mark by that call's pass, and in the
    page it was writing then, stays at the earlier instant until the later rollback is sent
    again once the earlier pass ended; so do the keys a later call named that a pass of an
    earlier call reaches after the later call was made, whether running then or spawned
    later, since such a call takes no mark. A task of the request's own (`TaskSet.spawn`)
    that runs as private work, so neither the answer, its time, its counted statements nor
    the request's trace depend on what it finds. A shutdown waits for it a while, then stops
    it (`drain_passes`); the next rollback of the namespace to the same instant writes what
    it left (`_roll_back_apart`)."""
    task = _PASSES.spawn(
        _roll_back_apart(
            org,
            namespace,
            version_at,
            as_of=as_of,
            memory_keys=memory_keys,
            windows=windows,
            now=now,
            applied_at=applied_at,
            actor=actor,
            apart=apart,
            whole=whole,
            ch=ch,
        ),
        name=APART_TASK,
    )
    _ROLLING[task] = (org, namespace, as_of.isoformat())
    task.add_done_callback(lambda t: _ROLLING.pop(t, None))


async def drain_passes(timeout_s: float) -> int:
    """Wait for the passes of `roll_back_apart` still running (at most `timeout_s`), then
    stop each one still running, logged with the namespace and the instant: the next
    rollback of that namespace to that instant writes what it left. Each stopped pass gets
    `_CLEANUP_S` to write its audit row. Returns how many were running. Shutdown calls it
    while the clients it writes through are open."""
    live = [t for t in _PASSES if not t.done()]
    if not live:
        return 0
    _, late = await asyncio.wait(live, timeout=timeout_s)
    for task in late:
        org, namespace, as_of = _ROLLING.get(task, ("", "", ""))
        log.warning(
            "namespace.rollback of %s/%s to %s stopped at shutdown: the next rollback of the "
            "namespace to that instant writes the keys it left",
            org,
            namespace,
            as_of,
        )
        task.cancel()
    if late:
        await asyncio.wait(late, timeout=_CLEANUP_S)
    return len(live)


async def _roll_back_apart(
    org: str,
    namespace: str,
    version_at: int,
    *,
    as_of: datetime,
    memory_keys: list[str] | None,
    windows: Mapping[str, int | None],
    now: datetime,
    applied_at: datetime,
    actor: str,
    apart: Sequence[str],
    whole: bool,
    ch: Any,
) -> None:
    """`roll_back_apart`'s pass. A key a required suite holds, a blacklist pattern refuses
    or a deletion refuses is left as it is (`_unrefused`), and so is one whose head only a
    person may change or was written since the call; the next page goes past each. A page
    that fails is logged and left, and the next goes on; a failed read, the wait for
    publication's included, ends the pass. The caller is told of none of it. Each value is
    checked against the regex work budget alone, as a worker checks it: no request waits on
    the pass. What it wrote, how many keys a check left (`left`) and how many turned
    protected since its read are audited with the label of each of those keys' rows and
    heads, so only a reader who reads all of them is served the row (`audit_label.served`).
    A pass that did not complete and counted no key, written, left or kept, whatever
    stopped it (a later call's pass, the wait, a failed read, every page failing, a
    shutdown), is audited too, every count 0, with an entry no label scope admits
    (`audit_label.unread_entry`), so no reader is served it. The rows it writes are noted
    for no audit row of the request (`audit_label.unnoted`)."""
    from server.memory.app import blacklist_guard
    from server.observability import audit

    blacklist_guard.per_value_budget()
    # The heads as they stood when the call was made: a write since is not rolled back.
    bound = record_bound_ns(now)
    applied = Applied(labels=[])
    # True once the last page was read and none failed: a pass a failure, a later call's
    # pass (`_overtaken`) or a shutdown (`drain_passes`) stopped writes its audit row as not
    # completed.
    completed = False
    try:
        async with _one_pass(org, namespace, bound, whole=whole) as newest:
            if not newest:
                log.info(
                    "namespace.rollback of %s/%s to %s wrote nothing: the pass of a later "
                    "rollback of the whole namespace was spawned first",
                    org,
                    namespace,
                    as_of.isoformat(),
                )
                return
            with _unseen(), audit_label.unnoted():
                await _wait_apart(org, list(apart))
                failed = stopped = False
                for name in apart:
                    page: svc.Page | None = svc.Page()
                    while page is not None:
                        if await _asked_again(
                            org, namespace, lambda: _overtaken(org, namespace, bound)
                        ):
                            failed = stopped = True
                            log.info(
                                "namespace.rollback of %s/%s to %s stopped: the pass of a "
                                "later rollback of the whole namespace was spawned",
                                org,
                                namespace,
                                as_of.isoformat(),
                            )
                            break
                        page = replace(page, upto=await _page_end(org, name, page, memory_keys, ch))
                        rows = await change_rows(
                            org,
                            name,
                            version_at,
                            memory_keys=memory_keys,
                            limit=_PAGE,
                            retention_days=windows[name],
                            now=now,
                            ch=ch,
                            page=page,
                        )
                        try:
                            await _roll_back_page(
                                org,
                                name,
                                rows[:_PAGE],
                                bound=bound,
                                applied_at=applied_at,
                                applied=applied,
                                ch=ch,
                            )
                        except Exception as e:  # noqa: BLE001 — a page that fails leaves its keys to the next rollback, not the pages after it
                            failed = True
                            log.warning(
                                "namespace.rollback left a page of keys of %s/%s as they were: %s",
                                org,
                                name,
                                error_summary(e),
                            )
                        page = _next_page(page, rows)
                    if stopped:
                        break
                completed = not failed
    except Exception as e:  # noqa: BLE001 — a key whose head the caller does not read changes nothing it is told
        log.warning(
            "namespace.rollback left keys of %s/%s as they were: %s",
            org,
            namespace,
            error_summary(e),
        )
    finally:
        counted = any(
            (
                applied.reinstated,
                applied.removed,
                applied.left,
                applied.reinstate_protected,
                applied.remove_protected,
            )
        )
        if counted or not completed:
            # What stopped it can turn on rows the caller may not read: no reader is served the row.
            labels = applied.labels if counted else [audit_label.unread_entry(namespace)]
            with _unseen():
                await audit.emit(
                    event_type="namespace.rollback",
                    org=org,
                    namespace=namespace,
                    actor=actor,
                    subject={
                        "as_of": as_of.isoformat(),
                        "version_at": version_at,
                        "reinstate": applied.reinstated,
                        "remove": applied.removed,
                        "skipped_protected": applied.reinstate_protected + applied.remove_protected,
                        "left": applied.left,
                        "completed": completed,
                        "apart": True,
                        "memory_keys": memory_keys or [],
                        audit_label.FIELD: labels or [],
                    },
                )


@contextlib.asynccontextmanager
async def _one_pass(org: str, namespace: str, bound: int, *, whole: bool) -> AsyncIterator[bool]:
    """As the pass is spawned, before it waits for anything, take the namespace's mark for
    the call made at `bound` when the call is `whole` (`_newest`), else read it
    (`_overtaken`), and yield False, holding nothing, when the pass of a later whole call
    took it first. Else hold the namespace's pass lease for the block
    (`leases.cluster_lease`), renewed, so no two passes of one namespace run at once on any
    replica, and yield True: a pass waits for the one running, however long it runs, and a
    shutdown stops a waiting pass as a running one (`drain_passes`). A lease store that
    does not answer is asked again (`_asked_again`)."""
    if whole:
        newest = await _asked_again(org, namespace, lambda: _newest(org, namespace, bound))
    else:
        newest = not await _asked_again(org, namespace, lambda: _overtaken(org, namespace, bound))
    if not newest:
        yield False
        return
    name = _LEASE_PREFIX + json.dumps([org, namespace])
    async with contextlib.AsyncExitStack() as stack:
        await _asked_again(
            org,
            namespace,
            lambda: stack.enter_async_context(
                leases.cluster_lease(name, ttl_s=_LEASE_TTL_S, wait_s=math.inf)
            ),
        )
        yield True


async def _asked_again[T](org: str, namespace: str, ask: Callable[[], Awaitable[T]]) -> T:
    """`ask()`, asked again while the lease store does not answer (LeaseUnavailable), each
    failure logged, after a pause that doubles from the first of `_RETRY_S` to the last: a
    pass that stopped there would leave the keys the call counted unwritten, and nothing
    would say so. A shutdown stops it in its pause (`drain_passes`)."""
    pause, longest = _RETRY_S
    while True:
        try:
            return await ask()
        except leases.LeaseUnavailable as e:
            log.warning(
                "namespace.rollback pass of %s/%s: the lease store did not answer, asked again "
                "in %.0f s: %s",
                org,
                namespace,
                pause,
                error_summary(e),
            )
        await asyncio.sleep(pause)
        pause = min(pause * 2, longest)


async def _newest(org: str, namespace: str, bound: int) -> bool:
    """Whether no pass of a whole call made after `bound` was spawned on the namespace
    before this one, read from the namespace's mark (`_MARK_PREFIX`), which this pass then
    takes. The take replaces only the row it read, and only when that row names no later
    call (`may_take_over`); one whose wait ends on a live mark of an earlier call, or on
    none, takes again, since such a mark expires within `_MARK_TTL_S`. So of passes
    spawned at once the latest call's holds the mark. One whose wait ends on a mark of its
    own call's instant counts as taken: no earlier call takes it over and a later one would
    name its own, and a store too slow to confirm a takeover within `_MARK_TTL_S` finds its
    own row stale and answers it as busy. A mark the keeper sweep deleted, an hour after it
    was taken, reads as none."""
    name = _mark_name(org, namespace)

    async def earlier(holder: str) -> bool:
        return _marked_bound(holder) <= bound

    while True:
        try:
            await leases.take(
                name,
                ttl_s=_MARK_TTL_S,
                wait_s=_MARK_WAIT_S,
                holder=f"{bound} {leases.default_holder()}",
                may_take_over=earlier,
                raise_busy=True,
            )
        except leases.LeaseBusy as e:
            if e.holder is not None and (marked := _marked_bound(e.holder)) >= bound:
                return marked == bound
            continue
        return True


async def _overtaken(org: str, namespace: str, bound: int) -> bool:
    """Whether the pass of a whole call made after `bound` took the namespace's mark, read
    as a pass that is not whole is spawned and before each page: the pass then stops, and
    the later call, which names no key, and its pass write the keys from that page on,
    those past its bound once it is sent again, as its `truncated` says. A store that does
    not answer raises LeaseUnavailable, which the pass asks again (`_asked_again`); a read
    refused for its arguments goes up as it is, as `leases.take`'s does, since asking
    again fails alike. A mark the keeper sweep deleted reads as none."""
    try:
        row = await leases.holder_row(_mark_name(org, namespace))
    except (ValidationError, pg.PostgresRefusedError):
        raise
    except Exception as e:  # a mark the store does not answer is asked again, as a take is
        raise leases.LeaseUnavailable(
            "the lease store did not answer", operation="namespace.rollback mark"
        ) from e
    return row is not None and _marked_bound(row.holder) > bound


def _mark_name(org: str, namespace: str) -> str:
    """The name of the namespace's mark (`_newest`)."""
    return _MARK_PREFIX + json.dumps([org, namespace])


def _marked_bound(holder: str) -> int:
    """The instant a mark's holder names (`_newest`); 0 for any other holder."""
    first = holder.split(" ", 1)[0]
    return int(first) if first.isdigit() else 0


async def _page_end(
    org: str, name: str, page: svc.Page, memory_keys: list[str] | None, ch: Any
) -> svc.Key | None:
    """The last key of `page`: the key `_PAGE` heads past its start in `loom.memory`'s key
    order, of `memory_keys` alone when named, read on the key columns alone
    (`key_slices.slice_end`). None when fewer heads are left."""
    start = None if page.after is None else (name, *page.after)
    end = await key_slices.slice_end(
        org, start, rows=_PAGE, namespace_filter=name, memory_keys=memory_keys, ch=ch
    )
    return None if end is None else (end[1], end[2], end[3], end[4])


def _next_page(page: svc.Page, rows: Sequence[Mapping[str, Any]]) -> svc.Page | None:
    """The page after `page`, whose read answered `rows`: past the last row it takes when
    the range holds more than `_PAGE` change rows, else past the range; None after the
    last range."""
    if len(rows) > _PAGE:
        return svc.Page(after=_key_of(rows[_PAGE - 1]))
    return None if page.upto is None else svc.Page(after=page.upto)


def _key_of(row: Mapping[str, Any]) -> svc.Key:
    """The key of a change row, as a page is bounded on it."""
    return (
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


async def _roll_back_page(
    org: str,
    name: str,
    rows: list[dict[str, Any]],
    *,
    bound: int,
    applied_at: datetime,
    applied: Applied,
    ch: Any,
) -> None:
    """Plan, check and write one page of the pass's change rows: each key by its history
    (`svc.plan_rollback`), but one whose head was written past `bound`, after the call, by
    any writer, and those a check refuses."""
    plan = svc.plan_rollback(rows, as_seen=False)
    plan.reinstate = [a for a in plan.reinstate if a.version_from <= bound]
    plan.remove = [a for a in plan.remove if a.version_from <= bound]
    plan.reinstate, policy = await _unrefused(
        org, name, plan, applied_at=applied_at, applied=applied, ch=ch
    )
    if plan.changes:
        await apply_rollback(
            org,
            name,
            plan,
            applied_at=applied_at,
            ch=ch,
            applied=applied,
            checked=Checked(policy, 0),
            apart=True,
        )


async def _unrefused(
    org: str,
    name: str,
    plan: svc.RollbackPlan,
    *,
    applied_at: datetime,
    applied: Applied,
    ch: Any,
) -> tuple[list[svc.RollbackAction], Mapping[tuple[str, str], int]]:
    """The moves of `plan`, reinstated keys of `name` whose head the caller does not read,
    that no check refuses, and the policy they were checked under
    (`blacklist_guard.capture_policy`). A key a required suite holds (`held_by_suite`),
    whose version a blacklist pattern matches or a deletion refuses, the checks
    `refuse_before_writes` makes of the caller's keys, is left out, and the rest go on: no
    caller can be told which key to take out. A pattern that matches counts no hit, which
    whoever reads the blacklist reads. Rows written over a head a blacklist sweep deleted
    are checked against the patterns read again, as `_refuse_swept` checks them before their
    batch. Each key left is counted in `applied` (`Applied.leave`). A key whose head is no
    longer the one its page read is not checked and not counted there: the apply leaves it
    (`_unmoved_reinstated`)."""
    from server.memory.app import blacklist_guard

    if not plan.reinstate:
        return [], {}
    refused = {h.identity for h in await held_by_suite(org, name, plan, ch=ch, apart=True)}
    policy = await blacklist_guard.capture_policy(org)
    for start in range(0, len(plan.reinstate), _INSERT_BATCH):
        pairs, _ = await _unmoved_reinstated(
            org, name, plan.reinstate[start : start + _INSERT_BATCH], exact=True, ch=ch
        )
        if any(is_sweep_tombstone(head) for _, head in pairs):
            blacklist_guard.read_again()
        rows = [_reinstate_row(historical, head, applied_at) for historical, head in pairs]
        _, gone = await refusals.without_forgotten(ch, rows, rows)
        matched = await blacklist_guard.matched_rows(rows, policy=policy)
        refused |= {store.identity_key(row) for row in [*gone, *matched]}
        applied.leave(
            *(
                (row, head)
                for row, (_, head) in zip(rows, pairs, strict=True)
                if store.identity_key(row) in refused
            )
        )
    return [a for a in plan.reinstate if identity(org, name, a) not in refused], policy
