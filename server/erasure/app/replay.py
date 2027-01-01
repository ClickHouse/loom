"""Erasures after a restore (`loom reconcile`).

A restore loses what was written after its point, and with it the effect of the
erasures made after it in the restored store. Each store records them for the other:
Postgres in `loom.erasure_ledger`, ClickHouse in `loom.erasure_requests`.

- An erasure the other store records as completed after the point runs again (`replay`)
  on the restored store, with no census: it would count the other store, which holds
  the user's later writes. A step the restored copy shows ran before the point (the
  saga was still running then) is not run again, for the same reason: the restored
  checkpoint's `steps_completed`, or the `pg_steps` the Postgres ledger row records in
  each Postgres step's own transaction. After a ClickHouse restore such a step runs
  again where the count described below finds a row in a table it owns. After a
  ClickHouse restore the steps are every one but the Postgres authority's own (they
  hold, and running them again would delete what the user wrote after the erasure),
  `memory.refusals.delivered`, which rolling-upgrade rule 153 explains,
  `worker_credentials.revoke`, which would ask a worker about accounts written after
  the erasure, and `authority_copy.forget`, which reaches a pre-copy, something only a
  ClickHouse-authority deployment has. A user
  erasure's rewrite of the user's name on other writers' documents runs whatever the
  restored checkpoint names, as in every run of the saga: no count reopens it. It
  rewrites a name set up to the second the erasure completed in, in Postgres's heads
  and owed rows and on ClickHouse's versions, and keeps one set after that second:
  Postgres was not restored, so it may hold a name the erasure did not cover. A user
  erasure's `llm_response_cache.delete` runs whatever the restored checkpoint names too:
  it deletes cached model responses of the org alone, which the next call stores again,
  and a replay runs it without asking its count. So do a namespace erasure's
  `ask_precedents.delete` and `llm_response_cache.delete`: they delete `memory.ask`
  precedents and cached model responses alone, which the next ask or call stores again.
  After a ClickHouse restore, where the restored checkpoint of a user, namespace or
  session erasure names a step the replay would otherwise run, the replay first counts
  the erasure's scope (`restored_residue`): the restored ClickHouse tables as the saga's
  census counts its ClickHouse tables, and for a namespace scope the rows of other
  namespaces its label names reach that its plan admits. Each step the checkpoint names
  that owns a table the count finds a row in runs again, in saga order and as a step the
  checkpoint does not name runs (`_reopened`, by `census.steps_to_reopen`); every other
  step it names stays left out. The pending row is written before the count and lists
  the steps the checkpoint names less those a replay runs whatever it names, so a count
  that fails leaves the erasure pending with no step run, and a run again counts again.
  A replay that leaves no step out and a speaker erasure's replay count nothing. A user
  erasure's steps key the person hashes of the user's verified emails that its saga
  pinned in the Postgres ledger row (`saga_steps.pin_person_hashes`), since the directory
  no longer ties those emails once `pg_personal.retire` ran. The erasure's ClickHouse row
  reads `failed` with REPLAY_PENDING_REASON while they run, a row the recovery worker
  never resumes (as the row of an erasure the reconcile holds back for a legal hold
  reads, until the run after the hold is placed again), and the saga's `completed` row and
  `erasure.completed` audit row (actor REPLAY_ACTOR) once all ran. After a Postgres restore
  only the Postgres steps run, on the restored copy, which a restore leaves with nothing
  written after the point, and the `loom.erasure_ledger` row is completed once they ran;
  ClickHouse's row and audit trail are as they were. For a user erasure the Postgres
  side of that name rewrite runs after them, whatever the restored row marks
  (`_scrub_restored_names`), and the row is completed once it ran: `<erased>` stands in
  for a name set up to the second the erasure completed in, in the restored heads and
  owed rows but those of a held document the erasure waits on (one it skipped keeps the
  name until its release) or that ClickHouse still names the user on, and a name set
  after that second stays. The promoted node of a failover may
  hold writes the deployment committed on it before it stopped: the reconcile refuses when
  one is in the scope of an erasure it would run again and was committed after that erasure
  completed, or when the journal dropped a memory write of that scope committed then, which
  it can no longer count (`later_writes`), since running it again would delete what no
  writer asked to delete. A speaker erasure's such step is `speaker.pg_reads`, whose
  later writes are the runs' reads first read since that name the person. Either way the
  replay answers' step runs too: it drops the org's whole cache, in both stores, as in any
  erasure. So does a user erasure's
  `namespaces.forget_optout_adder`: the registry row that holds an attribution opt-out
  list is a Postgres head, and the step marks nothing in the ledger row, so it runs
  whenever the erasure does. A replay names the second the erasure completed in
  (`completed_scope`), and the step takes the user off the entries they added by then
  alone: an entry they added in a later second is a new write, which keeps its adder
  (`later_writes` counts no entry of a list, only the registry row that holds one, where
  that row is the user's own collection). The step's rewrite takes a second above the row
  and never the clock, so a row it rewrites that still names another erased user as its
  owner is no later write to that user's erasure when the reconcile is run again. After a
  ClickHouse restore the step runs against the same head, which that restore left as it
  was: it finds an entry only where the user added one after the saga's step ran and by
  the second the erasure completed in. That write waits for a sender in its step, so with
  every process stopped it fails that erasure's run (PUBLICATION_PENDING, the head
  committed), and the next run, whose first mirror rebuild lands the row, finds nothing.
  A user erasure's `knowledge_sources.forget_accountable` runs whenever the erasure does
  for the same reason: under the Postgres authority the source registry rows it rewrites
  are heads, and it marks nothing. It writes `<erased>` in place of each accountable person
  of an audience binding whom the user's spellings name, taking the name alone: the
  binding stays, and admits nothing.
  A namespace erasure's `label_reached.erase` runs after a restore of either store too,
  and marks nothing in the ledger row, since its Postgres and ClickHouse deletes are one
  step: it erases the rows of other namespaces the request's reach plan admits, read from
  the row's `detail`, which Postgres's ledger row keeps as its saga registered it.
  A step that fails is reported, and the reconcile is run again; the next run selects the
  erasure again from the other store.
- An open erasure is left to the recovery worker (`requeue`): after a ClickHouse
  restore its checkpoint is written again with every step to run but the Postgres ones
  the ledger records as committed (when the restored row shows it ended, completed or
  abandoned, the ledger row is marked so instead); after a Postgres restore its ledger
  row, and its checkpoint with the Postgres steps the restore undid and both refusal
  captures reopened. After a Postgres restore the open erasures are those ClickHouse
  records with no terminal state. After a ClickHouse restore they are those the
  Postgres ledger records with no terminal state, or as abandoned since the point, that
  were requested within the days the recovery worker resumes (`pg_ledger.still_open`);
  one of either kind requested before those days is named by the reconcile for a new
  request (`left_to_the_operator`), and nothing is written for it unless the run also
  holds it back for a legal hold. The ledger row of a requeued erasure reads open:
  `requeue` clears an abandonment of it after the checkpoint. Of an org whose legal
  hold its journal replay did not make again the reconcile requeues an open session
  erasure alone: of every other open erasure it writes the restored row, where that row
  would still run, as `failed` with REPLAY_PENDING_REASON (`ledger.leave_to_reconcile`),
  and where the restored ledger holds no row of a user's or a namespace's requested less
  than 88 days before the run started it writes one in that state from the entry
  (`leave_waiting`), as for a completed one it holds back; it writes nothing to
  Postgres, where the ledger row is left as it is; the run after the hold is placed
  again requeues it, or a later erasure of the same scope ends its wait when it
  completes (`saga._end_waits`).
- After a Postgres restore, before either runs, the refusal rows the captures of each
  erasure the other store lists recorded, or of one it records as abandoned since the
  point or left pending by a replay, are copied back from ClickHouse's
  `loom.memory_refusals`, where each capture page also writes them (`copy_refusals`): a
  capture run again reads only what ClickHouse still holds, and a replay runs none.
- An abandoned erasure (out of attempts) is not run by a replay: the operator's
  `loom erasure-re-verify` owns it, but for one abandoned since the point of a
  ClickHouse restore: one requested within the days the recovery worker resumes is
  requeued with the open ones, and an older one is named by the reconcile for a new
  request (`left_to_the_operator`), since a day later neither the worker nor that
  command reads a request that old. After a Postgres restore the reconcile lists those
  abandoned since the point (`left_to_the_operator`), and a run again reads the steps
  the ledger row records and runs the Postgres steps it does not (`saga._run_steps`).
- On a deployment with no Postgres authority the governance journal is the other store
  (`entry_from_journal`): an erasure whose completion record (`erasure.receipt`) the
  journal holds runs again under the receipt's requester and times, and one with none is
  left to the recovery worker, under the requester and urgency its request record names,
  when it was requested within the hours of `ledger_sql.resumed`, and listed for re-issue
  otherwise. A speaker erasure run again finds its decisions again (`discover`) rather
  than purging the ones its saga recorded, since the restore took the saga's record of
  them back with ClickHouse. It finds them from the preview record the saga erases by, so
  one whose preview record is gone or too old to copy, as after a restore that took it
  back too, is listed for re-issue (`speaker_saga.preview_lost`).

A replay keeps the documents a legal hold covers, as the saga does: every step of
`DOCUMENT_STEPS` but `chunk_vectors.drop` runs beside the holds of the erasure's scope
(`_beside_holds`), read from `loom.legal_holds` as it is when the replay runs, and holds
that cannot be read fail the step before any statement. After a ClickHouse restore the
record of the held documents (`erasure_hold_waits.record`) runs last, whatever the
restored checkpoint names, and the completed row names it. Every head committed since
the restore point is owed again by then, so of the held heads a delivery still owes it
records those the erasure covered, under the bound of the name rewrite, the second
after the one the erasure completed in (`steps_pg.held_unpublished_heads`): a head
last committed before the bound; for a user's scope also a head the user wrote whose
text was written before it, and another writer's head that names the user since
before it; for a namespace's also a head first committed in its namespace before it
whose text was written before it. A commit that stores no new text, a save of the text
the document holds with no new original among them, carries the writer, the
text's time and the time of each name it does not set from the row it replaces, so a
kept document the user wrote, or any of a namespace's, is recorded however often such
a commit followed. A head whose text was written from the bound on gets no row, at an
address the erasure kept too, unless another writer wrote it and either it names the
user since before the bound (the release rewrites the name alone) or it does not name
the user and a row of the user's is stored at its address, in ClickHouse or as a
delivery not yet settled in Postgres, whatever the head's
times (the release erases the user's rows there and leaves the head). A revision
published from a draft takes the time of its publish, so one published from the bound
on gets none either, nor does a document moved into
the namespace since. A head left out stays after its hold is released, until an
erasure requested after the release reaches it. Those are addresses the restored
ClickHouse does not list: a document it lists is recorded whatever its head's times,
and the release erases at its address what the release of the scope erases there.

After a ClickHouse restore each of those steps and the record also read, under the same
bound, the heads of the scope that Postgres holds and the erasure covered
(`steps_held.covered_heads`): the rows the erasure's head delete selects, a user's own
heads or the heads of the erased namespaces, by each head's own times and whatever
holds are active, in an org whose record of the holds has a hold placed before the
bound and not released before the second before the erasure was requested, and none
in an org with no such hold. Each is a held document of the replay:
its restored rows and the originals it names stay, the record writes its `waiting` row
with the active holds that cover it, none when no hold does, and the release leg
erases the document on its first pass over the namespace that finds no active hold on
it. A head that cannot be read fails the step before any statement, as unreadable
holds do.

After a Postgres restore the two Postgres document steps leave out, by address, the
held documents of the scope that a `waiting` row of the erasure names, and no other
(`held_by_address`): a run of the erasure records a wait for each held document its
steps skip, and ClickHouse, which was not restored, holds the rows. The restored head
at a held address with no such row goes, as one outside the holds does: an address the
erasure erased with no hold on it, one whose row reads `done`, and one no run recorded
a row for. The name rewrite also leaves out a held document that a version ClickHouse
stores still names the user on before its bound. The deletion evidence
`pg_knowledge.delete` writes names no version of a document the filter keeps: its
read of ClickHouse leaves the filter's addresses out
(`steps_pg.documents_in_clickhouse`) and names the versions ClickHouse holds at every
other address of the scope. Under that filter a user's `pg_document_catalog.delete`
erases no original in ClickHouse, and keeps the user's upload records of the originals
the held documents name. No record runs.

External backends are not restored, so their steps are never run again. Every step is
idempotent, so a reconcile cut off is run again whole. A user erasure's
`chunk_vectors.drop` is not run again after a Postgres restore, though its two resets of
the document vector index are Postgres rows: the reconcile's reset of every index is
written over the pending one the restore may bring back.

The record of each erasure the reconcile runs again or requeues is written to the
governance outbox as the first write of `replay` and of `requeue`
(`saga.record_erasure_again`), after `copy_refusals` where that ran, and the steps a
replay runs are inside the removal path `erasure.request`, as quorum writes, as the
saga's own are (`_run_steps`).
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal

from server.core import governance_journal, pg, pg_lease, pg_registry
from server.core.ch import decision_reads
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.naming import is_mirror_name
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import label_reach, speaker_saga
from server.erasure.app.saga import (
    PG_STEPS,
    RECOVERY_WORKER_ACTOR,
    audit_actor,
    audit_namespace,
    checkpoint,
    record_erasure_again,
    request_row_template,
)
from server.erasure.app.saga_steps import (
    CH_AUTHORITY_STEPS,
    DOCUMENT_PEOPLE_STEP,
    DOCUMENT_STEPS,
    DOCUMENTS_TOMBSTONE_STEP,
    HOLD_WAITS_STEP,
    PG_AUTHORITY_STEPS,
    PG_ONLY_STEPS,
    ErasureStepError,
    beside_holds,
    census_contact_keys,
    census_spellings,
    erased_scope,
    folded_spellings,
    held_by_address,
    pinning_in,
    record_held_waits,
    scrub_pg_document_people_beside_holds,
    steps_for,
)
from server.erasure.domain.failure_reason import REPLAY_PENDING_REASON
from server.erasure.domain.ledger_sql import resumed
from server.erasure.domain.receipts import pin_detail
from server.erasure.domain.scopes import (
    census_scope_type,
    parse_namespace_list,
    parse_session_scope,
    shown_scope,
)
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import pg_ledger, steps_pg
from server.erasure.store import refusals as refusal_steps
from server.erasure.store.rows import RequestRow
from server.memory.domain import protection
from server.observability import audit

# The actor a replay's ledger rows and audit row name: a command, no principal.
REPLAY_ACTOR = "loom-reconcile"

Restored = Literal["clickhouse", "postgres"]


async def completed_since(restored: Restored, point: datetime) -> list[dict[str, Any]]:
    """The erasures the other store records as completed after `point`, oldest first."""
    if restored == "clickhouse":
        return await pg_ledger.completed_since(point)
    return await erasure_ledger.completed_since(point)


async def still_open(restored: Restored, point: datetime) -> list[dict[str, Any]]:
    """The erasures the reconcile leaves to the recovery worker. After a Postgres
    restore, those ClickHouse records with no terminal state. After a ClickHouse
    restore, those the Postgres ledger records with no terminal state, or as abandoned
    since `point`, that were requested within the days the recovery worker resumes."""
    if restored == "clickhouse":
        return await pg_ledger.still_open(point)
    return await erasure_ledger.still_open()


async def left_to_the_operator(restored: Restored, point: datetime) -> list[dict[str, Any]]:
    """The erasures the reconcile lists for the operator and runs no step of, oldest
    first. After a Postgres restore, those ClickHouse records as abandoned (out of
    attempts) since `point`, which the operator runs again; the replay of a governance
    journal makes again the record of one it selects that was requested within the hours
    of `ledger_sql.resumed`, and lists an older one's for re-issue. After a ClickHouse
    restore, those the Postgres ledger records with no terminal state, or as abandoned
    since `point`, that the open list leaves out (`still_open`): requested before the
    days the recovery worker resumes, which the operator requests again, and the replay
    of a governance journal skips the record of one."""
    if restored == "clickhouse":
        return await pg_ledger.past_recovery(point)
    return await erasure_ledger.abandoned_since(point)


# The refusal captures. Under the Postgres authority their rows are Postgres rows, one
# transaction a page, so a Postgres restore can undo some while ClickHouse's checkpoint
# still lists the step.
_CAPTURES = frozenset({"memory.refusals", "memory.refusals.delivered"})


async def copy_refusals(entries: Sequence[Mapping[str, Any]], point: datetime) -> int:
    """Copy back into Postgres, from their ClickHouse twin, the refusal rows the captures
    of each erasure in `entries` recorded, and of each abandoned since `point` or left
    pending by a replay (`erasure_ledger.stopped_since`), before any step runs again: a
    Postgres restore to `point` undid those committed after it, and no capture can record
    them again once a later step removed their sources. The rows read."""
    copied = 0
    for entry in [*entries, *await erasure_ledger.stopped_since(point)]:
        org, scope_type, value = entry["org"], entry["scope_type"], entry["scope_value"]
        if scope_type == "user_id":
            copied += await refusal_steps.copy_twin(org, "user_id", value)
        elif scope_type in ("namespace", "namespace_list"):
            # As the captures ran: over each namespace of the saga's scope, its mirrors too.
            scope = parse_namespace_list(value) if scope_type == "namespace_list" else value
            async with erased_scope(org, "namespace", scope) as expanded:
                for ns in sorted(set(erasure_mutations.namespaces_of(expanded))):
                    copied += await refusal_steps.copy_twin(org, "namespace", ns)
    return copied


def _replayed(scope_type: str, restored: Restored) -> list[tuple[str, Any]]:
    """The Loom steps a replay runs whole on the restored store, in saga order (the
    external backends and the census are never among them). Of a session saga's steps, a
    Postgres restore replays the deletion of its extraction jobs, its thread head, its
    message heads, its run reads and their item entries alone. After a Postgres restore
    `replay` adds the Postgres side of a user erasure's name rewrite
    (`_scrub_restored_names`)."""
    steps = steps_for(scope_type)
    if scope_type == "speaker":  # a ClickHouse restore runs all but the Postgres-only step
        pg_only = speaker_saga.SPEAKER_PG_ONLY_STEPS
        if restored == "clickhouse":
            return [(n, step) for n, step in steps if n not in pg_only]
        return [(n, step) for n, step in steps if n in PG_STEPS]
    if restored == "clickhouse":
        left_out = PG_AUTHORITY_STEPS | CH_AUTHORITY_STEPS
        return [(n, step) for n, step in steps if n not in left_out]
    return [(n, step) for n, step in steps if n in PG_STEPS]


async def later_writes(point: datetime) -> list[tuple[dict[str, Any], int | None]]:
    """The erasures completed after `point` whose Postgres steps, run again on Postgres
    restored to `point`, would delete writes committed after the erasure completed, each
    with how many, or None when the journal dropped some (`steps_pg.pg_written_after`). A
    restore holds none of them; the promoted node of a failover holds what the deployment
    committed on it before it stopped."""
    found: list[tuple[dict[str, Any], int | None]] = []
    for entry in await completed_since("postgres", point):
        count = await _written_after(entry)
        if count != 0:
            found.append((entry, count))
    return found


async def _written_after(entry: Mapping[str, Any]) -> int | None:
    """The writes in erasure `entry`'s scope committed after it completed that the steps the
    restored ledger row does not record would delete, or None when the journal dropped some.
    From the second after its completion's, as the ledger keeps whole seconds."""
    org, scope_type, value = entry["org"], entry["scope_type"], entry["scope_value"]
    marked = await pg_ledger.pg_steps(org, str(entry["id"]))
    alone = PG_ONLY_STEPS | speaker_saga.SPEAKER_PG_ONLY_STEPS
    steps = {n for n, _ in _replayed(scope_type, "postgres") if n in alone} - marked
    if not steps:
        return 0
    after = as_aware_utc(entry["completed_at"]) + timedelta(seconds=1)
    if scope_type == "speaker":
        # Its one such step deletes the person's runs' reads, found by their spellings.
        return await speaker_saga.pg_reads_written_after(org, str(value), after)
    if scope_type == "session":
        session = parse_session_scope(value)
        return await steps_pg.pg_session_written_after(
            org, session.namespace, session.session_id, after, steps
        )
    if scope_type == "user_id":
        # A step that finds the user's rows by a name they hold needs the user's spellings.
        spellings: list[str] = []
        if steps & steps_pg.SPELLING_STEPS:
            spellings = await census_spellings(org, "user_id", value)
        return await steps_pg.pg_written_after(
            org, "user_id", value, after, steps, spellings=spellings
        )
    scope = parse_namespace_list(value) if scope_type == "namespace_list" else value
    async with erased_scope(org, "namespace", scope) as expanded:
        names = sorted(set(erasure_mutations.namespaces_of(expanded)))
    return await steps_pg.pg_written_after(org, "namespace", names, after, steps)


def _journal_time(value: Any) -> datetime:
    return as_aware_utc(datetime.fromisoformat(str(value)))


def entry_from_journal(
    request: Mapping[str, Any], receipt: Mapping[str, Any] | None
) -> dict[str, Any]:
    """An erasure the governance journal holds as `replay` and `requeue` take a ledger's
    entry: from its `erasure.request` record and its `erasure.receipt` (each opened, its
    columns with its body under `body`; `receipt` None when the journal holds none). The
    receipt carries the saga's requester, urgency, times, completed steps and mirror mark,
    as given; the request record carries the requester and urgency too, which an earlier
    build's leaves out. `_request` reads either missing, and so a requester both records
    name by its digest (`governance_journal.text_field`). With no receipt the erasure is
    read as one that did not complete: the entry's `completed_at` is None, and its request
    time is the request record's commit, since the saga writes that record as it
    starts."""
    body = request.get("body") or {}
    done = (receipt or {}).get("body") or {}
    completed = done.get("completed_at")
    return {
        "id": str(body.get("erasure_id") or ""),
        "org": str(request.get("org") or ""),
        "scope_type": str(body.get("scope_type") or ""),
        "scope_value": str(body["scope_value"]),
        "requester": done.get("requester") or body.get("requester"),
        "urgency": done.get("urgency") or body.get("urgency"),
        "requested_at": _journal_time(done.get("requested_at") or request["committed_at"]),
        "completed_at": _journal_time(completed) if completed else None,
        "steps_completed": sorted(str(n) for n in done.get("steps_completed") or ()),
        "mirror_marked": bool(done.get("mirror_marked")),
    }


def _request(
    entry: Mapping[str, Any], actor: str = REPLAY_ACTOR
) -> tuple[ErasureRequestInput, RequestRow]:
    input = ErasureRequestInput(
        org=entry["org"],
        scope_type=entry["scope_type"],
        scope_value=entry["scope_value"],
        requester=str(entry.get("requester") or REPLAY_ACTOR),
        urgency="urgent" if entry.get("urgency") == "urgent" else "normal",
        reference=str(entry.get("reference") or ""),
    )
    row = request_row_template(
        erasure_id=str(entry["id"]),
        input=input,
        actor=actor,
        requested_at=to_naive_utc(entry["requested_at"]),
        attempts=1,
        mirror_marked=bool(entry.get("mirror_marked")),
        # A Postgres ledger entry holds no reference, and the detail its saga registered or
        # a user saga's pin.
        reference=str(entry.get("reference") or ""),
        detail=str(entry.get("detail") or pin_detail(entry.get("person_hashes"))),
    )
    return input, row


# The scopes whose erasure, held back, is left a row that waits where the ledger holds
# none of it. A session erasure is never held back. A speaker erasure refuses no memory
# intake (`scopes.may_cover_intake`), and its status reads a `detail` no entry holds.
_WAITING_SCOPES = frozenset({"user_id", "namespace", "namespace_list"})


async def leave_waiting(entries: Sequence[Mapping[str, Any]], *, started_at: datetime) -> None:
    """Write a row that waits for `loom reconcile`, `failed` with REPLAY_PENDING_REASON
    and no step done, for each erasure of `entries` held back for a legal hold that the
    ledger holds no row of (`ledger.live_rows`): a user's, a namespace's or a namespace
    list's, requested within the hours a reconcile started at `started_at` leaves an
    erasure to the recovery worker (`ledger_sql.resumed`), since the ledger drops the row
    of an older request within two days. The row is built as `replay` builds its first
    one (`_request`): under REPLAY_ACTOR, with the entry's requester, request time and
    privacy mark and its `detail` or pin. It refuses the memory intake the erasure may
    reach as the restored row of one held back does (`ledger.leave_to_reconcile`), until
    the run after the hold is placed again runs the erasure, whose row `trusted_row`
    trusts by its actor with no step done, or a later erasure of the same scope ends its
    wait (`saga._end_waits`). Nothing is written to Postgres or to the governance outbox:
    the erasure is still owed, and the run of it promotes its privacy mark. An entry that
    cannot be read as a request raises before any row of the call is written."""
    rows = [
        row
        for _input, row in (_request(e) for e in entries if e["scope_type"] in _WAITING_SCOPES)
        if resumed(row["scope_type"], as_aware_utc(row["requested_at"]), started_at)
    ]
    held = await erasure_ledger.live_rows([(row["org"], str(row["id"])) for row in rows])
    for row in rows:
        if (row["org"], str(row["id"])) in held:
            continue
        await checkpoint(
            row=row,
            status="failed",
            steps_completed=[],
            current_step=0,
            failure_reason=REPLAY_PENDING_REASON,
        )


async def _promote_mark(row: RequestRow) -> None:
    # A failed persistence must already make this run's later output opaque.
    row["mirror_marked"] = True
    if pg.enabled():
        await pg_ledger.record(row)
    await erasure_ledger.promote_mirror_mark(str(row["org"]), str(row["id"]))


async def _retain_mark(row: RequestRow) -> None:
    current = await erasure_ledger.mirror_mark(str(row["org"]), str(row["id"]))
    if current or row.get("mirror_marked"):
        await _promote_mark(row)


async def _scrub_restored_names(
    org: str, user_id: str, *, erasure_id: str, before: datetime
) -> int:
    """The Postgres side of a user erasure's name rewrite, for its replay after a Postgres
    restore: the filter by address of the user's held documents, read once for the
    erasure `erasure_id`, then ERASED in place of a name set before `before` in the heads
    and owed rows it does not leave out (`scrub_pg_document_people_beside_holds`). The
    filter keeps the held documents the erasure waits on and those a version ClickHouse
    stores still names the user on with a name set before `before`: ClickHouse is sent
    no rewrite, its versions were not restored, so a held head keeps the name its
    ClickHouse versions keep. HoldsUnreadable, before any statement of the rewrite,
    when the holds, the wait rows or the named versions cannot be read. The values
    rewritten."""
    spellings = await folded_spellings(org, user_id)
    held = await held_by_address(
        org,
        "user_id",
        user_id,
        erasure_id=erasure_id,
        spellings=spellings,
        names_before=before,
    )
    return await scrub_pg_document_people_beside_holds(org, spellings, held, before=before)


# The scopes whose sagas record the documents their document steps skipped beside
# legal holds; a session holds no document, and a speaker saga's steps read the holds
# and record their waits themselves.
_HELD_SCOPES = frozenset({"user_id", "namespace", "namespace_list"})

# The steps over stored answers that a replay after a ClickHouse restore runs
# whatever the restored checkpoint names, by scope: a user erasure's over
# loom.llm_response_cache, a namespace erasure's over loom.memory_ask_precedents and
# loom.llm_response_cache. Each deletes `memory.ask` precedents or cached model
# responses alone, which the next ask or model call stores again, so run again it
# deletes nothing a writer wrote, and a replay runs it without asking its count.
_NAMESPACE_ANSWER_STEPS = frozenset({"ask_precedents.delete", "llm_response_cache.delete"})
_STORED_ANSWER_STEPS: Mapping[str, frozenset[str]] = {
    "user_id": frozenset({"llm_response_cache.delete"}),
    "namespace": _NAMESPACE_ANSWER_STEPS,
    "namespace_list": _NAMESPACE_ANSWER_STEPS,
}

# The step a saga checkpoints its census under. The completed row of a replay lists
# the Loom steps alone.
_CENSUS_STEP = "verify.residue"


def _beside_holds(
    scope_type: str,
    name: str,
    step: Any,
    erasure_id: str,
    *,
    covered_before: datetime | None = None,
    in_force_from: datetime | None = None,
) -> Any:
    """`step` as the replay of erasure `erasure_id` runs it: a document step (only a user
    or namespace erasure has one) beside legal holds, as the erasure's own run runs it
    (`saga_steps.beside_holds`), so a document a hold covers keeps its rows, chunks,
    original and head and the names on it. The holds are the ones the stores hold when
    the step runs: after a ClickHouse restore, `loom.legal_holds` as the reconcile's legal
    holds step left it. `covered_before`: the replay's bound after a ClickHouse restore,
    under which the step also keeps the documents of the heads Postgres holds that the
    erasure covered, whatever holds are active (`saga_steps.beside_holds`), with
    `in_force_from`, the second before the erasure was requested; a replay after a
    Postgres restore gives neither.
    A step of the Postgres authority, which a replay runs after a
    Postgres restore alone, runs once under the filter by address
    (`saga_steps.held_by_address`), however many documents are held: it leaves out the
    held documents the erasure waits on.
    `beside_holds` past one filter runs a page of the scope's addresses in ClickHouse
    that no hold covers, and a completed erasure left none, so no page would reach the
    restored heads of a held namespace. In a namespace erasure's replay the catalog
    step deletes, in a held namespace, the restored catalog row of each original whose
    bytes are gone and that no held head names, with its upload records, and the upload
    records older than the sweep's minimum age whose original has no catalog row, as
    the erasure's own run does: it reads which those are from the stores, since the
    documents that named them are deleted. An original whose bytes stay, or that a held
    head names, keeps its restored rows. In a user erasure's replay a catalog row of a
    held namespace stays, and an upload record of the user's stays where a held
    document names its original, which the filter carries, and goes otherwise, as in
    the erasure's own run. Under this filter a user's catalog step erases no original
    in ClickHouse, which holds what the user wrote after the erasure.
    `chunk_vectors.drop` reads the held namespaces itself, as in the saga. Unreadable
    holds or wait rows fail the step before any of its statements."""
    if name not in DOCUMENT_STEPS - {"chunk_vectors.drop"}:
        return step
    kind = "user_id" if scope_type == "user_id" else "namespace"

    async def run(org: str, scope: str | Sequence[str]) -> int:
        if name in PG_ONLY_STEPS:
            held = await held_by_address(org, kind, scope, erasure_id=erasure_id)
            with erasure_mutations.doc_filter_scope(held):
                return await step(org, scope)  # type: ignore[no-any-return]

        def call() -> Awaitable[int]:
            return step(org, scope)  # type: ignore[no-any-return]

        user_id = str(scope) if kind == "user_id" else ""
        return await beside_holds(
            org,
            kind,
            scope,
            call,
            user_id=user_id,
            covered_before=covered_before,
            in_force_from=in_force_from,
        )

    return run


def _on_restored_clickhouse(name: str, step: Any, names_before: datetime) -> Any:
    """`step` with the keyword its replay after a ClickHouse restore binds. The name
    rewrite takes its bound, `names_before`. The documents step takes `rows_only`:
    neither the bucket nor Postgres was restored, and both hold what was uploaded after
    the erasure completed, so the step erases the scope's originals in the restored
    ClickHouse rows alone and deletes no object, no Postgres catalog row and no Postgres
    upload record. Every other step runs as in the saga."""
    if name == DOCUMENT_PEOPLE_STEP:
        return partial(step, before=names_before)
    if name == DOCUMENTS_TOMBSTONE_STEP:
        return partial(step, rows_only=True)
    return step


async def replay(
    entry: Mapping[str, Any], restored: Restored, point: datetime, *, discover: bool = False
) -> str:
    """Run a completed erasure `entry` again on the restored store, restored to `point`,
    under its own id; "completed" once every step ran, else the `ErasureStepError` of the
    first that failed. Its completed row carries no census (`erasure-re-verify` reads it
    unverified): one would count the other store's later writes. The erasure's record is
    written first (`record_erasure_again`); one that cannot be written ends the entry
    before any other write. With `discover`, a speaker erasure finds the decisions that
    quote the person again instead of purging only those its saga recorded, for a restore
    that took that record back."""
    input, row = _request(entry)
    erasure_id = str(entry["id"])
    await record_erasure_again(input, erasure_id, REPLAY_ACTOR)
    await _retain_mark(row)
    completed_at = to_naive_utc(entry["completed_at"])
    # A name set after the second the erasure completed in is a write it did not cover.
    # After a ClickHouse restore Postgres may hold one, and ClickHouse a version published
    # from it; after a Postgres restore the promoted node of a failover may. The bound is
    # the next second: a ledger row copied from ClickHouse keeps whole seconds.
    names_before = completed_at.replace(microsecond=0) + timedelta(seconds=1)
    if restored == "postgres":
        await pg_ledger.record(row)
        # A Postgres step the restored copy records as committed ran before the point:
        # run again, it would delete what the user wrote after it.
        marked = await pg_ledger.pg_steps(input.org, erasure_id)
        steps = [
            (n, _beside_holds(input.scope_type, n, step, erasure_id))
            for n, step in _replayed(input.scope_type, restored)
            if n not in marked
        ]
        if input.scope_type == "user_id":
            # The Postgres side of the name rewrite, last and whatever the restored row
            # marks: it deletes nothing, and no step of the Postgres authority owns it.
            # Not through `_beside_holds`: it reads the filter by address itself.
            rewrite = partial(_scrub_restored_names, erasure_id=erasure_id, before=names_before)
            steps.append((DOCUMENT_PEOPLE_STEP, rewrite))
        with erasure_mutations.completed_scope(completed_at):
            await _run_postgres_steps(input, erasure_id, steps, row, discover=discover)
        await pg_ledger.complete(input.org, erasure_id, completed_at)
        return "completed"
    # What the restored ledger says, from a row checkpointed before the point (its steps'
    # deletes are in every table the backup copied after its start) or one an earlier
    # run of the reconcile wrote: completed, nothing runs again; still running, the
    # steps it names as done do not run again (the saga was running at the point),
    # except the name rewrite, which runs whatever the checkpoint names (and only for a
    # name set up to the second the erasure completed in), the steps over the erasure's
    # stored answers (`_STORED_ANSWER_STEPS`), the record of held documents, and the
    # steps the count opens (`_reopened`). The pending row keeps that list for a run
    # again, and a run again counts again.
    trusted = await erasure_ledger.trusted_row(
        input.org, erasure_id, before=point, actor=REPLAY_ACTOR
    )
    if trusted is not None and trusted.get("mirror_marked") and not row.get("mirror_marked"):
        await _promote_mark(row)
    if trusted is not None and trusted["status"] == "completed":
        return "completed"
    # A hold released before the erasure was requested kept none of its heads: the read
    # of the heads the erasure covered counts the holds in force from the second before
    # the request, the second allowed between the clocks.
    in_force_from = row["requested_at"] - timedelta(seconds=1)
    always = {DOCUMENT_PEOPLE_STEP, HOLD_WAITS_STEP}
    always |= _STORED_ANSWER_STEPS.get(input.scope_type, frozenset())
    done = (set(trusted["done"]) if trusted is not None else set()) - always
    await checkpoint(
        row=row,
        status="failed",
        steps_completed=sorted(done),
        current_step=len(done),
        failure_reason=REPLAY_PENDING_REASON,
    )
    replayed = _replayed(input.scope_type, restored)
    done -= await _reopened(input, row, {n for n, _ in replayed if n in done})
    steps = [
        (
            n,
            _beside_holds(
                input.scope_type,
                n,
                _on_restored_clickhouse(n, step, names_before),
                erasure_id,
                covered_before=names_before,
                in_force_from=in_force_from,
            ),
        )
        for n, step in replayed
        if n not in done
    ]
    names = [n for n, _ in steps_for(input.scope_type)]
    if input.scope_type in _HELD_SCOPES:
        # The record of held documents, last and whatever the restored checkpoint
        # names: the wait rows are ClickHouse rows, restored to before the erasure, and
        # the document steps skipped the held documents again. Every head committed
        # since the point is owed again, so the bound of the name rewrite keeps the
        # owed heads it records to those the erasure covered: by a head's last commit,
        # or by its writer and the times of its text, its names and its first commit,
        # which a commit that stores no new text leaves as they were, but a name it sets.
        # A head whose text was written, or published from a draft, from the bound on
        # gets no row, but another writer's that names the user since before it, or
        # that does not name the user where a row of the user's is stored at its
        # address, in ClickHouse or as a delivery not yet settled in Postgres.
        steps.append(
            (
                HOLD_WAITS_STEP,
                lambda org, scope: record_held_waits(
                    org,
                    input.scope_type,
                    scope,
                    erasure_id=erasure_id,
                    reference=row["reference"],
                    before=names_before,
                    in_force_from=in_force_from,
                ),
            )
        )
        names.append(HOLD_WAITS_STEP)
    with erasure_mutations.completed_scope(completed_at):
        await _run_steps(input, erasure_id, steps, row, discover=discover)
    await checkpoint(
        row=row,
        status="completed",
        steps_completed=sorted(names),
        current_step=99,  # the saga's terminal row
        completed_at=completed_at,
    )
    await audit.emit(
        event_type="erasure.completed",
        org=input.org,
        namespace=audit_namespace(input.scope_type, input.scope_value),
        actor=audit_actor(row),
        subject={
            "erasure_id": erasure_id,
            "scope_type": input.scope_type,
            "scope_value": shown_scope(input.scope_type, input.scope_value),
            "requester": input.requester,
            "replayed": True,
        },
        request_id=erasure_id,
    )
    return "completed"


async def census(entry: Mapping[str, Any], point: datetime) -> dict[str, int] | None:
    """The residue census of a completed erasure `entry` that `replay` ran again on a
    restored ClickHouse, per table, counted as its saga's `verify.residue` counts the
    tables: a user's under each of their spellings and the person hashes its saga
    pinned, a namespace scope with its mirrors and the rows of other namespaces its names
    reach that its plan admits (`label_reach.residue`), a speaker's by its own census. It
    counts under the second the erasure was recorded in (`recorded_scope`), as the
    replay's steps run: a predicate that carries that bound (`*_UP_TO`) counts up to it,
    every other table whatever the scope holds. None for an erasure whose saga completed
    before `point`, and nothing is counted: the row a restore to `point` is trusted with
    (`ledger.trusted_row`) reads completed and names the saga's census step, so its
    deletes are in the restored copy and its own census counted none; what its scope
    stored after it is not the erasure's to delete, and a reached row of another
    namespace stored after its census (`label_reach.residue`) is left to
    `loom erasure-re-verify --completed-since`. A row the reconcile completed names
    no census step, and that erasure is counted on every run. The document bucket is not
    counted: a restore does not take it back, so it holds what the scope wrote after the
    erasure. Only `loom reconcile` of a deployment with no other store calls it: over one
    that was not restored, it would count the user's later writes too."""
    input, row = _request(entry)
    trusted = await erasure_ledger.trusted_row(
        input.org, str(entry["id"]), before=point, actor=REPLAY_ACTOR
    )
    if trusted is not None and trusted["status"] == "completed" and _CENSUS_STEP in trusted["done"]:
        return None
    scope_type = census_scope_type(input.scope_type)
    with erasure_mutations.recorded_scope(row["requested_at"]):
        if scope_type == "speaker":
            run = await speaker_saga.start_run(
                input.org, str(entry["id"]), input.scope_value, row, replay=True
            )
            return await speaker_saga.speaker_residue(run)
        return await _scope_counts(input, row, erasure_census.residue_census)


async def _scope_counts(
    input: ErasureRequestInput, row: RequestRow, count: Callable[..., Awaitable[dict[str, int]]]
) -> dict[str, int]:
    """`count`, a census of `erasure.store.census`, over the scope of a user, namespace
    or session erasure as its saga reads that scope: a user's spellings and the person
    hashes its saga pinned, a namespace scope with its mirrors, and beside the counts of
    a namespace scope the rows of other namespaces its names reach that its plan admits
    (`label_reach.residue`). The caller names the second the erasure was recorded in."""
    scope_type = census_scope_type(input.scope_type)
    scope: str | list[str] = input.scope_value
    if input.scope_type == "namespace_list":
        scope = parse_namespace_list(input.scope_value)
    spellings = await census_spellings(input.org, scope_type, scope)
    with pinning_in(row) if scope_type == "user_id" else contextlib.nullcontext():
        contact_keys = await census_contact_keys(input.org, scope_type, scope)
    async with erased_scope(input.org, scope_type, scope) as expanded:
        out = await count(
            input.org, scope_type, expanded, spellings=spellings, contact_keys=contact_keys
        )
        if scope_type == "namespace":
            out.update(await label_reach.residue(input.org, expanded, row))
        return out


async def restored_residue(input: ErasureRequestInput, row: RequestRow) -> dict[str, int]:
    """The rows of the scope of a user, namespace or session erasure in the restored
    ClickHouse, per table, as its replay counts them before its steps. The ClickHouse
    tables as the saga's census counts them (`census.table_residue`): the same
    predicates, a user under each spelling and the person hashes its saga pinned, a
    namespace scope with its mirrors, the counts bounded in time stopping at the second
    the erasure was recorded in, the rows a legal hold keeps left out, and under the
    Postgres authority the rows that name another user of the message keys a user
    erasure recorded, which the census reads under the erasure's saga scope
    (`steps_pg.erased_messages`). For a namespace scope also, under `REACHED_RESIDUE`
    keys, the rows of other namespaces its names reach that its plan admits
    (`label_reach.residue`): in each table the step erases from, the document versions
    at an address no hold covers, in a derived shadow the turns a capture stored apart
    that the reached rows still name, for which it reads the links held for retry, and
    under the Postgres authority the heads the step erases or blanks and, for those
    turns, the memory heads that stay. It counts no other row of the Postgres authority
    and no object of the document bucket: neither was restored, and each holds what the
    scope stored after the erasure. Decision statements: a short count leaves a step
    out."""
    with (
        erasure_mutations.saga_scope(str(row["id"])),
        erasure_mutations.recorded_scope(row["requested_at"]),
        decision_reads(),
    ):
        return await _scope_counts(input, row, erasure_census.table_residue)


async def _reopened(input: ErasureRequestInput, row: RequestRow, left_out: set[str]) -> set[str]:
    """Those of the steps `left_out`, the ones a replay after a ClickHouse restore would
    leave out because the restored checkpoint names them, that it runs again: the owners
    of each table its count finds a row in (`restored_residue`), by the rule a resumed
    saga opens its checkpointed steps by (`census.steps_to_reopen`). None, and no count,
    where it leaves no step out, and for a speaker erasure."""
    if not left_out or input.scope_type == "speaker":
        return set()
    counts = await restored_residue(input, row)
    return erasure_census.steps_to_reopen(counts, census_scope_type(input.scope_type)) & left_out


async def _run_postgres_steps(
    input: ErasureRequestInput,
    erasure_id: str,
    steps: list[tuple[str, Any]],
    row: RequestRow,
    *,
    discover: bool = False,
) -> None:
    """`_run_steps` on a restored Postgres. A step that writes a registry row whole (the
    opt-out adder's) answers once a sender landed the row's mirror delivery, and a
    reconcile of a stopped deployment runs beside no sender. The deliveries' wait is left
    to the end of the steps, and one that runs out fails nothing: the heads are committed,
    and the reconcile rebuilds the mirror from them once the erasures ran
    (`server.cli.restore`). A step's own failure leaves as an `ErasureStepError`. The
    replay after a ClickHouse restore runs its steps outside this block: the rebuild that
    meets an owed delivery follows the erasures of a Postgres restore alone."""
    with contextlib.suppress(pg_lease.PublicationPending):
        async with pg_registry.landing():
            await _run_steps(input, erasure_id, steps, row, discover=discover)


async def _run_steps(
    input: ErasureRequestInput,
    erasure_id: str,
    steps: list[tuple[str, Any]],
    row: RequestRow,
    *,
    discover: bool = False,
) -> None:
    """`steps` in order over the erasure's scope, as its saga runs them: each under its
    name in the mutation tag, a user erasure's keying the person hashes its saga pinned
    (`saga_steps.pin_person_hashes`), the label reach reading its plan from the request
    row, its failure an `ErasureStepError` naming it, and all of them, a speaker erasure's
    included, inside the removal path `erasure.request` and the erasure's exemption from
    the memory protection, as quorum writes, as the saga's own run. `discover` reaches a
    speaker saga's steps (`replay`)."""
    from server.core import namespace_write_marks as marks

    with governance_journal.journalled_by("erasure.request"), protection.exempt("erasure"):
        if input.scope_type == "speaker":
            await speaker_saga.replay_steps(
                input.org, erasure_id, input.scope_value, row, steps, discover=discover
            )
            return
        # As `run_saga` sets them.
        scope: str | list[str] = input.scope_value
        if input.scope_type == "namespace_list":
            scope = parse_namespace_list(input.scope_value)
        # As the user and the namespace saga move it, around the steps; a session's none.
        if input.scope_type != "session":
            await marks.bump(input.org, marks.ORG_WIDE, "erasure")
        with (
            erasure_mutations.saga_scope(erasure_id),
            erasure_mutations.recorded_scope(row["requested_at"]),
            pinning_in(row) if input.scope_type == "user_id" else contextlib.nullcontext(),
            label_reach.request_scope(row),
        ):
            for name, step in steps:
                with erasure_mutations.step_scope(name):
                    try:
                        if input.scope_type == "user_id":
                            await step(input.org, scope)
                        elif input.scope_type == "session":
                            # One session of one namespace: it names no mirror.
                            session = parse_session_scope(input.scope_value)
                            await step(input.org, session.namespace, session.session_id)
                        else:
                            async with erased_scope(input.org, "namespace", scope) as expanded:
                                if not row.get("mirror_marked") and any(
                                    is_mirror_name(ns)
                                    for ns in erasure_mutations.namespaces_of(expanded)
                                ):
                                    await _promote_mark(row)
                                await step(input.org, expanded)
                    except Exception as e:
                        raise ErasureStepError(name, e) from e
        if input.scope_type != "session":
            await marks.bump(input.org, marks.ORG_WIDE, "erasure")


async def requeue(entry: Mapping[str, Any], restored: Restored, point: datetime) -> None:
    """Leave an open erasure `entry` to the recovery worker on the store restored to
    `point`. The erasure's record is written first (`record_erasure_again`), also for an
    entry the restored row shows ended; one that cannot be written ends the entry before
    any other write. Under the Postgres authority an abandonment of its ledger row is
    cleared after the checkpoint."""
    # The saga the recovery worker resumes keeps this actor on every row it writes: not
    # REPLAY_ACTOR, whose rows a later reconcile trusts whatever their time.
    input, row = _request(entry, actor=RECOVERY_WORKER_ACTOR)
    await record_erasure_again(input, str(entry["id"]), REPLAY_ACTOR)
    await _retain_mark(row)
    if restored == "postgres":
        await pg_ledger.record(row)
        # The restore undid the Postgres steps that committed after its point; those the
        # restored copy records stay done (a step commits its mark before ClickHouse's
        # checkpoint names it), so the resume leaves later writes alone.
        kept = await pg_ledger.pg_steps(input.org, str(entry["id"]))
        done = set(entry.get("steps_completed") or [])
        # The captures run again: the scope's intake is still blocked, so a rerun refuses
        # no later write. A refusal the restore undid whose rows a later step removed is
        # among those `copy_refusals` copied back before this runs.
        steps = sorted((done - PG_STEPS - _CAPTURES) | kept)
        row["attempts"] = int(entry.get("attempts") or 1)
    else:
        # The erasure ended before the point, but its Postgres ledger row missed it (a
        # completion `saga._complete_ledger_row` could not write, an abandonment
        # `recovery._abandon` could not): the restored row says so, and is left as it is.
        trusted = await erasure_ledger.trusted_row(
            input.org, str(entry["id"]), before=point, actor=REPLAY_ACTOR
        )
        if trusted is not None and trusted.get("mirror_marked") and not row.get("mirror_marked"):
            await _promote_mark(row)
        if trusted is not None and trusted["status"] in ("completed", "abandoned"):
            if pg.enabled():
                ended = trusted["status"]
                mark = pg_ledger.complete if ended == "completed" else pg_ledger.abandon
                await mark(input.org, str(entry["id"]), trusted["completed_at"])
            return
        # ClickHouse lost every checkpoint after its point: every step runs again but the
        # Postgres ones the live authority records as committed (none for an entry from
        # the journal). The resumed saga is an ordinary one: its external steps, its
        # census and its announcement run.
        steps = sorted(set(entry.get("pg_steps") or []))
    await checkpoint(
        row=row,
        status="in_progress",
        steps_completed=steps,
        current_step=len(steps),
    )
    if pg.enabled():
        # After the checkpoint, as `saga._checkpoint_running` orders them: the ledger
        # row of an erasure left to the recovery worker reads open before its first step.
        await pg_ledger.reopen(input.org, str(entry["id"]))
