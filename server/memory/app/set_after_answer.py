"""memory.set of an ordinary memory, a new key or under ClickHouse alone a key's next value:
the answer follows the row's insert, under Postgres its commit, and its vectors and conflict
verdict follow the answer.

Before the answer the write stores what the answer and its refusals need: its label state,
the row through the write fence (the erased-content, review-rule, protection and
required-suite refusals), its audit receipt, its same-key supersession and the entity
projection's in-flight mark, which a graph walk on any process reads (`graph_write_marks`).
The answer's `conflict_verdict` is "pending". Under Postgres the row is committed owing its
search document, with no vectors staged, and the lanes publish it to ClickHouse after the
answer; a read by key serves the committed head at once. A key's next value also stores,
right after its row, a stub of its search document over the replaced value's
(`_document_stub`), and its graph work runs beside the answer, in flight for every process
from before it (`_revision_graph_beside`). A key whose head under the row's name the caller
is not served is a new key to the request: the stub over that head's document is sent by
the step beside its embed, as private work (`_cover_hidden_head`).

After the answer (`after_write.schedule`, step `loom-set-verdict`) the write embeds the row,
writes its search document, then reaches its verdict and lands it on the row while the row
still holds the content judged (`conflicts.judged_write`); the status mirror carries it to
the document, and a hash-only audit row (`VERDICT_EVENT`) records a conflict, a close pinned
row or a duplicate, which the write's receipt could not; a key's next value then runs the
restate probe of the value it replaced (`restates.after_set`). A step that fails records a
`set.verdict` drop (`step_failed`), and one cancelled at shutdown records one too
(`cancelled`). What the step spends is a `worker.set_verdict` ledger row under the write's
identity: the request's own row took its total when it answered.

Another op can change the row before its document is in, and then finds no document to
mirror its change onto. So the document is built from the row as it is now (under Postgres
the authority's head), whatever its status, and written again when the row has a newer
version after the insert (`_write_search_document`): it ends as the document of a write that
waits does. Under Postgres the document goes in once the lanes published the row, or its
lease ran out. A row retired or made a duplicate meanwhile keeps its document, which a
search for replaced or past facts reads, and is not judged. A row that was deleted, holds
other content or became `high` is owed neither.

The check judges only the rows written before its own (`check_on_commit`'s `inserted`: each
row's `updated_at` second, then its version): of two close writes that both answer before
their verdict, the later is judged against the earlier once the earlier step's document is
in, and the earlier never against the later. When the earlier step's embed ends last,
neither is judged against the other, as with two writes sent at once. A write that waits
checks before its own insert and reads every stored row; a write never retires the row that
retired its own since its check (`conflicts.apply_refines`), nor marks itself a duplicate of
a row marked a duplicate of it (`_land_duplicate`).

A step that fails or is cancelled before its document is in queues the row for the embedding
worker (`embed_queue.queue_written`). A process that stops first leaves it to the worker's
orphan scan, under Postgres to the stub the lanes send once its commit is
`pg_memory.STAGE_MISS_AFTER_S` old. A key's next value keeps its held stub in either case,
which the queue writes nothing over and the orphan scan passes over: the worker fills it
once its hold ends. The row then gets its vector with no verdict, and a key's next value
with no restate probe of the value it replaced; a later write close to it is judged against
it. A step whose every insert dropped the document, since the row kept changing, queues the
row too, records a `set.verdict` drop (`document_dropped`), and still reaches its verdict.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import time
from datetime import timedelta
from typing import Any

import server.memory.store as memory_repo
from server.core import audit_label, label_scope, pg
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemorySetOutput
from server.memory.app import (
    after_write,
    conflicts,
    embed_queue,
    pg_admission,
    restates,
    set_chunks,
)
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.drops import record_drop
from server.memory.app.set_commit import (
    _answers_at_commit,
    _entity_projection_tail,
    _insert_stub,
    _land_plain_clickhouse,
    _land_plain_row,
    _lift_before_insert,
    _note_revised_value,
    _only_reinforces,
    _peer_in_read_scope,
    _receipt_for_set,
    _relations_and_follow,
    _revision_graph_beside,
    _set_embed,
    _SetWrite,
    _store_label_state,
    _stored_status,
    _whole_seconds,
    conflict_check,
    count_write,
    restates_open_idea,
    supersede_same_key,
)
from server.memory.domain import memory_stage
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.memory_types import is_embedded
from server.memory.domain.sensitivity import receipt_hash
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import pg_memory, pg_publish, refusals
from server.memory.store.conflict_resolver import OWED_MARK, stamp_judged
from server.memory.store.lifecycle import finish_followups
from server.memory.store.rows import (
    MemoryRow,
    attested_flag,
    build_memory_version_row,
    identity_key,
)
from server.observability import audit, cost_accumulator, degradations
from server.observability.otel import traced
from server.settings import settings
from server.workers.cost_event import emit_worker_cost_event_for

log = logging.getLogger(__name__)

# The step that embeds the row and reaches its verdict after the answer.
VERDICT_STEP = "loom-set-verdict"
# The audit event of a verdict the step lands: the write's receipt says `pending`.
VERDICT_EVENT = "memory.set.verdict"

# not a setting: how often a step writes a document whose row changes under each insert
_DOCUMENT_WRITES_MAX = 3

# The writes of this process admitted to answer before their verdict, each until its step
# ends, or until the write ends when it started none.
_admitted = 0


def answers_before_verdict(w: _SetWrite) -> bool:
    """Whether an embedded write answers once its row is in: stored in the namespace it
    names (not a labelled write's shadow), no `relations`, under Postgres a new key as the
    caller sees it (no version of it served, `_SetWrite.existing`) that answers at its
    commit (not of a profile section, `_answers_at_commit`), not pinned, not a proposal,
    no precondition, a value its excerpt holds whole (no chunks), no ask for the verdict
    (`wait_for_verdict`, a dry run), and fewer than `memory_set_verdict_steps_max` writes
    admitted on this process (`_admitted`). Under Postgres a live head the caller is not
    served counts as none, as a deleted one does: the decision and the answer it gives
    read the served version alone, so neither tells the caller such a head exists. The
    step covers its document (`_cover_hidden_head`)."""
    input = w.input
    return not (
        (pg.enabled() and (w.existing is not None or not _answers_at_commit(w)))
        or w.stored_apart
        or input.relations
        or input.pinned
        or input.proposed
        or input.dry_run
        or input.if_match_sha256
        or input.wait_for_verdict
        or set_chunks.cuts_into_chunks(input.value, input.memory_type, input.memory_key)
        or _admitted >= settings.memory_set_verdict_steps_max
    )


async def insert_then_judge(w: _SetWrite, ch: Any, cfg_task: Any, embedder: Any) -> MemorySetOutput:
    """The label state, the row and its document's stub (`_document_stub`), its receipt and
    the rest of what it owes before the answer (`_tail_before_answer`), then the answer; the
    vectors and the verdict follow it (`judge_after_answer`)."""
    global _admitted
    _admitted += 1  # with no await since `answers_before_verdict` read it
    input = w.input
    step = None
    failed = False
    try:
        await _store_label_state(w)
        cfg = await cfg_task
        try:
            await _land_row(w, ch, embedder.model_name)
        finally:
            if w.inserted:
                await finish_followups(
                    _tail_before_answer(w, ch, cfg), name="memory.set.post_insert"
                )
    except Exception:
        failed = True
        raise
    finally:
        if w.inserted:  # the row is stored, whatever failed after its insert
            step = after_write.schedule(
                judge_after_answer(
                    w,
                    ch,
                    cfg_task,
                    embedder,
                    # a receipt that failed is held in `pending`, which fails the request too
                    counted=failed or w.pending is not None,
                ),
                name=VERDICT_STEP,
                # a graph walk waits for it, since it can retire or flag a peer
                scope=(input.org, input.namespace),
                cancel_at_drain=True,
            )
        if step is None:
            _release()
        else:  # a step cancelled before it starts runs no code of its own
            step.add_done_callback(_release)
    return MemorySetOutput(
        retyped_from=w.retyped_from,
        version=w.version,
        pinned=input.pinned,
        memory_id=w.memory_id,
        content_sha256=w.new_sha,
        namespace=input.namespace,
        memory_key=input.memory_key,
        degraded=degradations.current(),
        conflict_verdict="pending",
        status=_stored_status(w),
    )


async def _land_row(w: _SetWrite, ch: Any, model: str) -> None:
    """The row and its receipt: under Postgres committed, its publication left to the lanes
    (`_land_plain_row`); on ClickHouse inserted above a delete that landed meanwhile, with
    its document's stub over the head the caller is served (`_document_stub`; `model`, the
    embedder's). The stub over a head it is not served is the step's (`_cover_hidden_head`):
    a write at a new key sends none in its request."""
    if pg.enabled():
        try:
            await _land_plain_row(w, ch, high=False, document_follows=True)
        finally:
            if w.inserted:
                await _receipt_for_set(w, ch, "pending")
    else:
        await _lift_before_insert(w, ch)
        stub = _document_stub(w, model) if w.existing is w.head else None
        await _land_plain_clickhouse(w, ch, high=False, verdict="pending", stub=stub)


def _release(_step: asyncio.Task[Any] | None = None) -> None:
    """Give back an admitted write's place."""
    global _admitted
    _admitted -= 1


async def _tail_before_answer(w: _SetWrite, ch: Any, cfg: Any) -> None:
    """What the insert owes before the answer besides its receipt: the same-key
    supersession, which changes the rows a read serves, and a new key's entity projection's
    in-flight mark; then the follow of the rows the supersession retired. A key's next value
    leaves its projection, which closes the edges of the value it replaced, and the follow
    to a task beside the answer (`_revision_graph_beside`)."""
    input = w.input
    _note_revised_value(w)
    await after_write.await_followups(
        [
            supersede_same_key(w, ch, cfg),
            *(
                _entity_projection_tail(
                    input,
                    memory_id=w.memory_id,
                    content_sha256=w.new_sha,
                    revised=False,
                    answered_at_commit=_answers_at_commit(w),
                )
                if w.projects_graph and not w.had_existing_row
                else ()
            ),
        ]
    )
    if w.had_existing_row:
        await _revision_graph_beside(w, ch)
    else:
        await _relations_and_follow(w, ch)


def _document_stub(w: _SetWrite, model: str) -> dict[str, Any] | None:
    """A stub of the row's search document, with no vector, over the document of the head it
    replaces: a search reads each key's newest document and ranks none without a vector, so
    it serves neither value until the step's document replaces the stub. The stub takes the
    row's version, which is above every copy of the head's document (`version_over`, the
    write fence's lift); the step's document takes it too and, inserted later, is the one
    kept. The stub waits `orphan_vector_reconcile_grace_seconds` for the embedding worker,
    which leaves it to the step and fills it once the hold ends, when the step failed or was
    lost. `model`: the embedder's, which the step's document takes. None over a deleted
    head, one with no document, or for a write whose head's document serves it
    (`_head_document_serves`)."""
    head = w.head
    if (
        head is None
        or head.tombstoned_at is not None
        or not is_embedded(head.memory_type, head.sensitivity)
        or _head_document_serves(w)
    ):
        return None
    input = w.input
    excerpt, _, _ = embedding_texts(
        input.memory_type, input.value, w.serialized_value, input.memory_key
    )
    stub = memory_repo.search_document_row(
        w.memory_row,
        embedding_model=model,
        embedding=[],
        key_embedding=[],
        key_text="",
        excerpt=excerpt,
    )
    grace = timedelta(seconds=settings.orphan_vector_reconcile_grace_seconds)
    stub["embed_retry_at"] = utc_now() + grace
    return stub


async def _embed_and_note(w: _SetWrite, embedder: Any) -> None:
    """The row's vectors (`_set_embed`); under Postgres, as soon as they are in, this
    process's note of them: until the row's document is in, a commit on this process
    measures the row by this vector and clears it when it is far
    (`pg_admission.remember`)."""
    await _set_embed(w, embedder)
    if pg.enabled():
        pg_admission.remember(identity_key(w.memory_row), w.version, w.embedding)


async def _published_then_covered(w: _SetWrite, ch: Any, model: str) -> None:
    """Under Postgres the wait for the lanes to publish the row, which the row's document
    and a stub over a hidden head's both follow: a search's gap leaves the row's delivery
    out from then, since its writer inserts its document. Every step waits for it, stub or
    none, so a step over a hidden head and one at a new key wait alike. The wait reads
    whether the row is published from `POLL_S` after its delivery comes due, or at once
    when that has passed, and its reads are at least `POLL_S` apart
    (`pg_publish.own_write_published`): at most ceil((T - due) / `POLL_S`) reads, and at
    least one, for a publication at T, so 1 to 5 at the defaults (a lane claims the
    delivery at its first pass of `pg_publish_interval_ms` after it is due and sends it
    within one `POLL_S`), all after the answer. Then the stub over a hidden head's document
    (`_cover_hidden_head`)."""
    if pg.enabled():
        await pg_publish.own_write_published(pg_memory.MEMORY_ROW)
    await _cover_hidden_head(w, ch, model)


async def _cover_hidden_head(w: _SetWrite, ch: Any, model: str) -> None:
    """The stub of the row's search document over the document of the head it replaces
    (`_document_stub`) when that is a head the caller is not served, whose document would
    otherwise serve its readers the replaced value until the step's, as private work: it
    adds no statement, metric, span or note to the request or the step, and its log lines
    are logged once it ends from no request (`logs_apart`), though the step runs in a copy
    of the request's context. A write served a live version under Postgres waits for its
    verdict (`answers_before_verdict`). The step sends it beside its embed and awaits it
    before it writes the row's document, so the stub lands first; what that costs the
    step's time is in `judge_after_answer`. The replaced value serves the head's readers
    between the row and the stub, and, when the stub is not sent, until the step's
    document, or under Postgres the lanes' stub once the commit is
    `pg_memory.STAGE_MISS_AFTER_S` old."""
    if w.existing is w.head:  # served, or none: the request covered it
        return
    stub = _document_stub(w, model)
    if stub is None:
        return
    with degradations.scoped(), private_work(logs_apart=True):
        await _insert_stub(stub, ch)


def _head_document_serves(w: _SetWrite) -> bool:
    """Whether the head's search document serves a write that only reinforces the head
    (`_only_reinforces`): every other column a document copies from its row is unchanged
    too, its entities, attestation and label columns among them. Its reinforcement count and
    time keep their earlier values until the step's document is in and, when the step stores
    none, until the key is written again or `memory.reindex` runs with `force`."""
    row, head = w.memory_row, w.head
    labels = label_scope.DEPENDENT_COLUMNS
    return (
        w.existing is head
        and _only_reinforces(w)
        and str(row.get("run_id") or "-") == str(head.run_id or "-")
        and sorted(row.get("entities") or []) == sorted(head.entities or [])
        and _whole_seconds(row.get("invalid_at")) == _whole_seconds(head.invalid_at)
        and attested_flag(row) == attested_flag(head.model_dump())
        and label_scope.carried(row, labels) == label_scope.carried(head, labels)
    )


async def judge_after_answer(
    w: _SetWrite, ch: Any, cfg_task: Any, embedder: Any, *, counted: bool
) -> None:
    """Embed the row `insert_then_judge` answered for, write its search document, then reach
    its verdict and land it (the module docstring). The write's outcome is counted here,
    unless its request failed after the insert and counted it (`counted`).

    The embed (`_embed_and_note`) runs beside the wait for the row's publication under
    Postgres and the stub over a hidden head's document after it
    (`_published_then_covered`). With the provider call taking E, the stub's send S and
    the publication P left at the step's start (0 on ClickHouse), a step over a hidden
    head ends max(0, S - max(0, E - P)) later than one at a new key: no later while the
    provider call outlasts the stub, under Postgres the publication and the stub."""
    input = w.input
    stored = "updated" if w.had_existing_row else "created"
    outcome = stored
    owed = True  # the row's search document, until it is written or owed no more
    started = time.monotonic()
    cost_accumulator.begin_op()
    try:
        # Beside the embed: under Postgres every step's wait for the row's publication.
        await after_write.await_followups(
            [_embed_and_note(w, embedder), _published_then_covered(w, ch, embedder.model_name)]
        )
        cfg = await cfg_task
        head, marked, owed = await _write_search_document(w, ch, cfg)
        if owed:
            log.warning("memory.set %s: every insert of its document was dropped", w.memory_id)
            record_drop(
                input.org, input.namespace, "set.verdict", "document_dropped", item=input.memory_key
            )
        if head is None or head["status"] not in SERVED_STATUSES:
            return
        # Its `updated_at` second, as its peers are dated (`written_before`): a key's next
        # value keeps the `created_at` of its first.
        written_s = calendar.timegm(w.memory_row["updated_at"].utctimetuple())
        _, result = await conflict_check(w, cfg_task, inserted=(written_s, w.version))
        with traced("memory.set.late_verdict", verdict=result.verdict):
            judged = str(head["content_sha256"])
            landed = await _land_verdict(w, ch, cfg, result, judged=judged)
            outcome = landed or stored
        if not marked and conflicts.resolver_mark(result) is not None:
            with sequential_reads():  # the vector row the verdict's status mirror wrote
                await stamp_judged(head, mark=OWED_MARK, ch=ch)
        # The probe takes the verdict that landed: a duplicate, merge or pinned verdict that
        # left the row served, and a conflict that flagged no peer, probe as a clear one.
        unmarked = result.verdict == "conflict" and not landed
        if unmarked or (
            landed != "duplicate" and result.verdict in ("duplicate", "merge", "rejected")
        ):
            result = ConflictResult(verdict="clear", peers=[])
        await restates.after_set(w, result, cfg)
    except asyncio.CancelledError:
        record_drop(input.org, input.namespace, "set.verdict", "cancelled", item=input.memory_key)
        raise
    except Exception as e:  # noqa: BLE001 — the row is stored; see the module docstring
        log.warning(
            "memory.set %s: its step after the answer failed: %s", w.memory_id, error_summary(e)
        )
        record_drop(input.org, input.namespace, "set.verdict", "step_failed", item=input.memory_key)
    finally:
        emit_worker_cost_event_for(
            org=input.org,
            namespace=input.namespace,
            operation="worker.set_verdict",
            started=started,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
        )
        if not counted:  # before the queue write: a step cancelled in it has stored its row
            count_write(outcome)
        if owed:
            await embed_queue.queue_written([w.memory_row], ch=ch)


async def _land_revert(w: _SetWrite, ch: Any, result: Any) -> str:
    """Restore the superseded value and retire the live row and this stored undo text.

    The row is already in. Retiring it too leaves one live value, the restored one.
    "" when the history moved: the stored text stays.
    """
    from server.memory.domain.conflicts import ConflictPeer

    input = w.input
    undo = ConflictPeer(
        memory_id=w.memory_id,
        memory_key=input.memory_key,
        similarity=1.0,
        pinned=False,
        canonical="",
        value=w.serialized_value,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        namespace=input.namespace,
    )
    version = await conflicts.apply_revert(
        org=input.org,
        namespace=input.namespace,
        restore=result.restore_peer,
        retire=[*list(result.refined_peers or []), undo],
        ch=ch,
    )
    return "merged" if version is not None else ""


async def _land_verdict(w: _SetWrite, ch: Any, cfg: Any, result: Any, *, judged: str) -> str:
    """Land the check's `result` on the row while it holds the content `judged` hashes;
    returns the outcome it gave the write (`count_write`): `conflicted`, `duplicate`, or ""
    when it left the row as stored."""
    input = w.input
    if result.verdict == "conflict":
        peers = [p.memory_id for p in result.peers]
        landed = await conflicts.mark_peers_conflicted(
            org=input.org,
            new_memory_id=w.memory_id,
            peer_ids=peers,
            namespace=input.namespace,
            expected_sha256=judged,
            expected_applies_when=w.memory_row["applies_when"],
        )
        if landed != "conflict":
            return ""
        await _audit_verdict(w, judged, verdict="conflict", status="conflicted", peers=peers)
        return "conflicted"
    if result.verdict == "reverts" and result.restore_peer is not None:
        return await _land_revert(w, ch, result)
    if result.verdict == "refines" and result.refined_peers:
        follows: list[Follow] = []
        flagged: set[str] = set()
        await conflicts.apply_refines(
            org=input.org,
            namespace=input.namespace,
            new_memory_id=w.memory_id,
            new_memory_key=input.memory_key,
            refined_peers=result.refined_peers,
            ch=ch,
            expected_sha256=judged,
            reason=result.refine_reason,
            expected_applies_when=w.memory_row["applies_when"],
            follows=follows,
            flagged=flagged,
        )
        follow_beside_response(
            org=input.org,
            namespace=input.namespace,
            pairs=follows,
            op="memory.set",
            agent=input.agent,
            user_id=input.user_id,
        )
        return "conflicted" if w.memory_id in flagged else ""
    canonical = str(result.duplicate_of_id or result.existing_memory_id or "")
    if result.verdict in ("duplicate", "merge") and canonical:
        return await _land_duplicate(w, ch, cfg, result, canonical, judged=judged)
    # A close pinned row flags the row conflicted with it, and stays as it is.
    blocker = str(result.pinned_blocker_id or "")
    if result.verdict == "rejected" and blocker:

        def flagged_by_pin(row: Any) -> dict[str, Any]:
            named = [str(m) for m in row.conflict_with]
            if blocker not in named:
                named.append(blocker)
            return {"status": "conflicted", "conflict_with": named}

        pinned_flag = await conflicts.mark_judged_write(
            org=input.org,
            namespace=input.namespace,
            memory_id=w.memory_id,
            expected_sha256=judged,
            expected_applies_when=w.memory_row["applies_when"],
            update=flagged_by_pin,
        )
        if not pinned_flag:
            return ""
        await _audit_verdict(w, judged, verdict="rejected", status="conflicted", peers=[blocker])
        return "conflicted"
    return ""


async def _land_duplicate(
    w: _SetWrite, ch: Any, cfg: Any, result: Any, canonical: str, *, judged: str
) -> str:
    """Mark the row a duplicate of `canonical`, or of the row that one was itself marked a
    duplicate of since the check. It stays as it is when that row is no longer served (its
    end passed since the check included), is the row itself, or is an idea nobody decided
    that the row restates as decided (`restates_open_idea`). A merge also reinforces the
    canonical when the input allows it (`_reinforce`) and the writer may read it, as the
    merge of a write that waits does. A late merge counts as a duplicate, since its row is
    stored."""
    input = w.input
    canonical_row = await _stored(w, canonical)
    if canonical_row is not None and canonical_row.status == "duplicate":
        canonical = str(canonical_row.duplicate_of or "")
        canonical_row = await _stored(w, canonical) if canonical else None
    if (
        canonical_row is None
        or canonical == w.memory_id
        or canonical_row.status not in SERVED_STATUSES
        or memory_stage.row_ended(canonical_row)
        or restates_open_idea(w, canonical_row)
    ):
        return ""
    landed = await conflicts.mark_judged_write(
        org=input.org,
        namespace=input.namespace,
        memory_id=w.memory_id,
        expected_sha256=judged,
        expected_applies_when=w.memory_row["applies_when"],
        update=lambda _row: {"status": "duplicate", "duplicate_of": canonical},
    )
    if not landed:
        return ""
    await _audit_verdict(w, judged, verdict=result.verdict, status="duplicate", peers=[canonical])
    if result.verdict == "merge" and input._reinforce and _peer_in_read_scope(canonical_row):
        await conflicts.auto_reinforce_peer(input, canonical, ch=ch, cfg=cfg)
    return "duplicate"


async def _audit_verdict(
    w: _SetWrite, judged: str, *, verdict: str, status: str, peers: list[str]
) -> None:
    """The hash-only audit row of a verdict the step landed on the row holding the hash
    `judged` (left out for a `high` row, as on its receipt: `receipt_hash`): the `status` it
    left and the `peers` it was reached against (the canonical row of a duplicate). The
    audit row carries the label of each row it names, so a reader the label scope keeps from
    any of them is not served it, and it leaves out a peer deleted or replaced since the
    check, whose head the read no longer returns. Never raises: a failed read of the peers
    drops the audit row, and `audit.emit` counts an insert that fails."""
    input = w.input
    try:
        heads = await memory_repo.heads_by_ids_for_write(
            input.org, input.namespace, peers, strong=True
        )
    except Exception as e:  # noqa: BLE001 — the verdict is landed; only its audit row is lost
        audit.count_dropped(VERDICT_EVENT, 1)
        log.warning(
            "memory.set %s: its verdict's audit row was not written: %s",
            w.memory_id,
            error_summary(e),
        )
        return
    named = [peer for peer in peers if peer in heads]
    await audit.emit(
        VERDICT_EVENT,
        org=input.org,
        namespace=input.namespace,
        actor=w.writer_actor or "-",
        subject={
            "memory_id": w.memory_id,
            "memory_key": input.memory_key,
            **receipt_hash({**w.memory_row, "content_sha256": judged}),
            "verdict": verdict,
            "status": status,
            "peers": named,
            **audit_label.subject_field(w.memory_row, *(heads[peer] for peer in named)),
        },
    )


async def _document_head(w: _SetWrite, ch: Any) -> dict[str, Any] | None:
    """The row as last written, whatever its status; None when it was deleted, holds other
    content or is no longer embedded (made `high`): it is owed no document."""
    key = identity_key(w.memory_row)
    heads = await memory_repo.memory_rows_by_identity_keys(
        [key], ch=ch, sequential=memory_repo.read_your_writes_enabled()
    )
    row = heads.get(key)
    if (
        row is None
        or str(row.memory_id) != w.memory_id
        or row.applies_when != w.memory_row.get("applies_when", [])
        or not is_embedded(row.memory_type, row.sensitivity)
    ):
        return None
    head = build_memory_version_row(row)
    # By the value, as the document's insert compares it: an attestation stores the hash of
    # the value as served, which differs from the one sent for a null member or a whole float.
    return head if refusals.holds(head, w.new_sha) else None


async def _stored(w: _SetWrite, memory_id: str) -> MemoryRow | None:
    """The row `memory_id` of the write's namespace as last written, whoever may read it."""
    return await memory_repo.get_by_id(
        memory_id,
        org=w.input.org,
        namespace=w.input.namespace,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
    )


async def _write_search_document(
    w: _SetWrite, ch: Any, cfg: Any
) -> tuple[dict[str, Any] | None, bool, bool]:
    """The row's search document, with the conflict resolver's mark when another session
    holds the key (`same_key_mark`); its BM25 statistics after it. The row is read again
    after each insert: an op that changed it before the document was in mirrored nothing,
    and the insert drops a document whose row changed its status or content
    (`refusals.publication`), so a newer version writes the document again
    (`_DOCUMENT_WRITES_MAX` times at most). A later op finds the document. One whose row
    was deleted meanwhile is retired. Under Postgres the step waited for the row's
    publication first (`_published_then_covered`). Returns the row as last read
    (`_document_head`), whether the document carries the mark, and whether the row is still
    owed one."""
    head = await _document_head(w, ch)
    if head is None:
        return None, False, False
    mark = await conflicts.same_key_mark(
        None,
        org=w.input.org,
        namespace=w.input.namespace,
        memory_row=head,
        policy=cfg.policy,
    )
    written: list[dict[str, Any]] = []
    for _ in range(_DOCUMENT_WRITES_MAX):
        document = memory_repo.search_document_row(
            head,
            embedding_model=w.embedder.model_name,
            embedding=w.embedding,
            key_embedding=w.key_embedding,
            key_text=w.key_text,
            excerpt=w.excerpt,
            conflict_checked_at=mark,
        )
        with traced(
            "ch.insert.memory_embeddings",
            table="loom.memory_embeddings",
            embedding_dim=w.embedder.dim,
        ):
            written = await memory_repo.insert_embedding_rows([document], ch=ch) or written
        head = await _document_head(w, ch)
        if head is None:
            await memory_repo.retire_copies_under_unembedded_heads(written, ch=ch, sequential=True)
            return None, False, False
        if head["version"] == document["version"]:
            break
    after_write.index_late_rows(written, ch=ch)
    return head, mark is not None, not written
