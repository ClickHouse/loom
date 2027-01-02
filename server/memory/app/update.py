"""memory.update and memory.update_by_id: revise a live row in place under
its identity, the preconditions a revision checks, and the embedding row it
re-emits."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from fastapi import HTTPException

from server.code.app.member_writes import assert_own_row
from server.core import (
    audit_label,
    idempotency,
    label_scope,
    pg,
    pg_lease,
    request_work,
)
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import (
    ChecksRequiredError,
    IdempotentConflictError,
    PreconditionFailedError,
)
from server.core.hashing import served_content_sha256
from server.core.hashing import sha256_value as _content_sha256
from server.core.naming import is_shadow, named, target_of
from server.core.vectors import codes_state
from server.embedding import get_embedder
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm.embedding_route import Stored
from server.memory.api.models_crud import (
    MemoryAmendInput,
    MemorySetInput,
    MemorySetOutput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
    MemoryUpdateCandidate,
    MemoryUpdateInput,
    MemoryUpdateOutput,
)
from server.memory.app import (
    after_write,
    disclose_row,
    graph_holders,
    graph_write_marks,
    labels,
    pin_guard,
    restates,
    share,
    webhooks,
    write_notes,
)
from server.memory.app import provenance as app_provenance
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.conflicts import same_key_mark
from server.memory.app.edge_links import (
    drop_redeclared_edges_beside,
    drop_undeclared_edges_beside,
    owes_undeclared_drop,
    project_revised_edges,
)
from server.memory.app.high_fence import fence_high, fenced_once_committed, may_have_landed
from server.memory.app.projection_errors import ProjectionScope
from server.memory.app.set_commit import pinned_peer_refusal
from server.memory.app.set_entities import (
    declared_entities,
    revision_entities,
    stored_entities,
)
from server.memory.app.triple_projections import (
    project_stated_relations,
    project_stated_types,
)
from server.memory.app.write import (
    StoredApart,
    handle_memory_set,
    nested_value_refusal,
    revised_label,
    revision_label,
)
from server.memory.domain import (
    admission,
    fact_scope,
    memory_stage,
    protection,
    review_policy,
    suite_gate,
)
from server.memory.domain import lock as _lock
from server.memory.domain.delete_marks import carried_trace, copied_trace
from server.memory.domain.embed_text import _build_embed_text, key_axis_text
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.grounding import CITED
from server.memory.domain.memory_types import is_embedded
from server.memory.domain.proposal_review import served_sha256
from server.memory.domain.record_kinds import carry_state
from server.memory.domain.resolved_head import stale_hash_refusal
from server.memory.domain.sensitivity import receipt_hash
from server.memory.domain.temporal_sql import SERVED_STATUSES, past_end
from server.memory.domain.trust import attests, row_content_sha256
from server.memory.store import key_write_lock, pg_memory, protection_gate
from server.memory.store.inserts import insert_memory_versions
from server.memory.store.lifecycle import finish_followups
from server.memory.store.pg_memory import AdmissionContendedError, ContendedBeforeCommitError
from server.memory.store.rows import (
    KeyInNamespace,
    identity_key,
    identity_of,
    json_column,
    key_in_namespace,
    row_field,
    serves_unread_text,
    version_over,
    written_now,
)
from server.observability.budget_shape import note_budget_shape

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from server.core.ifc import EvidenceClass
    from server.memory.domain.conflicts import WriteConfig
    from server.memory.domain.labels import LabelSet
    from server.memory.domain.sensitivity import Sensitivity
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)


async def _embed_value_and_key(
    embedder: Any, embed_text: str, key_text: str, retired_text: str = "", *, stored: Stored
) -> tuple[list[float], list[float], list[float]]:
    """Document vectors for the value, the optional key and the optional replaced text,
    stored where `stored` names, in one provider request; [] for one not given."""
    texts = [embed_text, key_text] if key_text else [embed_text]
    vectors, retired = await restates.embed_with_retired(
        embedder, texts, retired_text, stored=stored
    )
    return vectors[0], vectors[1] if key_text else [], retired


def _cf_start_write_config(org: str, existing: Any, checked: bool) -> Any:
    """The write-config prefetch for a revision, read on the row's target: a derived shadow
    holds no configuration of its own. A resolved empty config when the row takes no
    conflict check (every field None: the readers fall back to their own reads)."""
    from server.memory.app import conflicts as _cf
    from server.memory.domain import conflicts as conflict_rules

    if not checked:
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        fut.set_result(conflict_rules.WriteConfig())
        return fut
    return _cf.start_write_config(
        org, target_of(existing.namespace), existing.memory_type, existing.memory_key
    )


async def _revision_supersession(
    org: str,
    existing: Any,
    serialized_value: str,
    tags: Sequence[str],
    ch: Any,
    policy: str | None,
    follows: list[Follow],
    *,
    expires_at: datetime | None,
    valid_to: datetime | None,
    person_attested: bool = False,
) -> None:
    """Same-key supersession for a revision; `policy` None reads it. `tags`: the
    revision's, which with the row's type, its pin and `person_attested` (the row's
    attestation binds the revised text) give its stage (an undecided row retires
    nothing). `expires_at`, `valid_to`: the revision's ends (one past them retires nothing
    either)."""
    from server.memory.app.key_supersession import supersede_same_key_rows

    batch = [
        {
            "memory_id": str(existing.memory_id),
            "memory_key": existing.memory_key,
            "value": serialized_value,
            "user_id": existing.user_id,
            "session_id": existing.session_id,
            "memory_type": existing.memory_type,
            "tags": list(tags),
            "pinned": existing.pinned,
            "verification": "human" if person_attested else "",
            "expires_at": expires_at,
            "valid_to": valid_to,
        }
    ]
    await supersede_same_key_rows(
        org=org,
        namespace=existing.namespace,
        new_rows=batch,
        ch=ch,
        follows=follows,
        policy=policy,
        agent=str(existing.agent),
    )


async def _supersede_and_probe(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    ch: Any,
    cfg: WriteConfig,
    follows: list[Follow],
    *,
    person_attested: bool,
    pipeline: bool,
    retired_vec: list[float],
    landed: Any,
    op: str,
) -> None:
    """Same-key supersession, exactly as memory.set runs it after its insert: a writer's own
    revision retires the older rows of its key, one nobody asked for retires none. Beside
    it, the restate probe of the value the revision replaced (`restates`), which reads rows
    of other keys only and flags them after the response. A revision of a row of a derived
    shadow runs neither, as memory.set's row stored there runs neither
    (`set_commit._SetWrite.stored_apart`, `restates.after_set`)."""
    if is_shadow(str(memory_row["namespace"])):
        # A read under the shadow's name reads rows of other label sets than the
        # revision's (every row stored there, with no caller), and the target's rows would
        # retire or be flagged for text their readers may not read.
        return
    probe = restates.revision_probe(existing, memory_row, retired_vec, op=op, cfg=cfg)
    jobs: list[Awaitable[Any]] = [restates.after_revision(probe, landed)]
    if not pipeline:
        jobs.append(
            _revision_supersession(
                existing.org,
                existing,
                str(memory_row["value"]),
                memory_row["tags"],
                ch,
                cfg.policy,
                follows,
                person_attested=person_attested,
                expires_at=memory_row["expires_at"],
                valid_to=memory_row["valid_to"],
            )
        )
    await after_write.await_followups(jobs)


async def handle_memory_update_by_id(
    input: MemoryUpdateByIdInput,
    *,
    in_namespace: str | None = None,
    at_key: KeyInNamespace | None = None,
) -> MemoryUpdateByIdOutput:
    """Update a memory's `value` by memory_id. Re-uses the existing
    memory_key + identity tuple; writes a new ReplacingMergeTree row
    with a bumped version so FINAL collapses to the updated content.

    Embedding row is also rewritten when the memory_type is searchable,
    so memory.search picks up the new content. `in_namespace`: the namespace an
    in-process caller read the row in, written there and in no other holder of the id.
    `at_key` also restricts the read to the selected writer and key within that namespace.
    Such a caller's revision takes no label from the request's reads: it stores the label
    the caller derived for what it writes (`_label`, as a memory.set caller for no request
    passes one, the decision miner's from its document) joined with the row's, and the
    row's own when it passes none. A wire call that sends content takes the label its
    writer's reads give it, joined with the row's (`_label_revision`).
    Returns updated=False when memory_id doesn't resolve to a live row. A share's dry
    run (`per_item_outcome: labelled` with `dry_run`) answers the share's per-item parts
    after its checks, with updated=False, and stores nothing.
    """
    import server.memory.store as memory_repo
    from server.memory.app.id_namespace import (
        namespace_for_id,
        namespace_named,
        refuse_wildcard_row,
    )
    from server.operations.base import Role

    if input.disclosure is not None:
        return await disclose_row.handle_disclosure_by_id(input, input.disclosure)
    disclose_row.refuse_without_disclosure(input)
    ch = get_client()
    if share.asks_share(input):
        share.refuse_changes(input)
    # A write by org-wide id: WRITER on the row's namespace (a derived shadow's target),
    # which the transport had no namespace to bind; a namespace the caller cannot write
    # reads as not found. The writer of a row its label hides from it may still revise it.
    own = app_provenance.writer_actor() or ""
    if in_namespace is None:
        namespace = await namespace_for_id(
            input.org, input.memory_id, Role.WRITER, strong=True, own_actor=own
        )
    else:
        namespace = await namespace_named(input.org, target_of(in_namespace), Role.WRITER)
    if namespace is None:
        if share.asks_share(input) and in_namespace is None:
            # A share by the row's person refused 403 when they read it and cannot write
            # it; to anyone else, the id holds no row.
            await share.refuse_unwritten(input.org, input.memory_id)
            return _no_live_row()
        # A lookup by the id serves no row: its answer is `_no_live_row`'s. A caller in
        # process named the namespace, and its call keeps its own note and marks.
        return _no_live_row() if in_namespace is None else MemoryUpdateByIdOutput(updated=False)
    refuse_wildcard_row(namespace)
    existing = await memory_repo.get_by_id(
        input.memory_id,
        org=input.org,
        namespace=in_namespace if at_key is not None and in_namespace is not None else namespace,
        fresh=True,
        # With a hash precondition the read must be of the latest version.
        strong=True,  # always — the head feeds a write
        scope=WHOLE_NAMESPACE,
        own_actor=own,
        at_key=at_key,
    )
    if existing is None:
        return _no_live_row()
    await gate_row("memory.update_by_id")
    try:
        shared = await share.prepare(input, existing) if share.asks_share(input) else None
    except share.NotShared:
        return _no_live_row()
    if shared is not None and input.dry_run:
        # The share's answer as it would be stored, after the checks its write runs first,
        # the pinned rows its new readers read among them, and nothing stored.
        _refuse_unrevisable(input, existing, op="memory.update_by_id")
        if shared.columns is not None:
            await pin_guard.refuse_relabelled(
                existing, shared.columns, ch=ch, items_read=shared.items_read
            )
        return MemoryUpdateByIdOutput(updated=False, dry_run=True, **share.answer(shared))
    if shared is not None:
        input.char_limit = shared.char_limit
    (noted,) = await write_notes.for_writes(input.org, namespace, [_stated(input, existing)])
    notes, input._types = noted.notes, noted.types
    with _value_carried(input.value is not None):
        out = await _update_live_row(
            input,
            existing,
            ch,
            op="memory.update_by_id",
            own_actor=own,
            shared=shared,
            labelled=in_namespace is None,
        )
    if not out.updated:
        return _no_live_row()
    if shared is not None:
        for name, part in (await share.finished(shared, "memory.update_by_id")).items():
            setattr(out, name, part)
    if notes and out._states_facts:
        out.ontology_notes = write_notes.answered(notes)
    return out


def _stated(
    input: MemoryUpdateInput | MemoryUpdateByIdInput, existing: MemoryRow
) -> write_notes.Stated:
    """What a revision of `existing` states, for its notes and the types it stores: its
    triples, its `entity_types` and the entities the revised row names, as the revision
    gives them (`_revision_entities`): when it sends none, all the stored ones over an
    unchanged value, else the stored ones the new value still names."""
    sha = "" if input.value is None else _content_sha256(input.value)
    entities = _revision_entities(input.entities, existing, input.value, sha, high=False)
    if entities is None:  # the row keeps its entities
        entities = public_entities(existing.entities)
    return write_notes.Stated(input.relations, input.entity_types, entities)


def _sends_content(input: MemoryUpdateInput | MemoryUpdateByIdInput) -> bool:
    """Whether a revision sends any of its row's content: a value, tags, concepts,
    entities, or the facts it states and their types. One that sends none (a cap, a
    revival, a confidence) writes the row's content again, labelled as the row is."""
    sent = (input.value, input.tags, input.concepts, input.entities, input.entity_types)
    return any(f is not None for f in sent) or bool(input.relations)


async def _label_revision(
    input: MemoryUpdateInput | MemoryUpdateByIdInput,
    existing: MemoryRow,
    drawn_from: Mapping[str, Any] | None = None,
) -> None:
    """The label the writer's reads give a revision of `existing` that sends content
    (`write.revision_label`), with the label it was `drawn_from` joined, computed once a
    keyed resend found no revision its key recorded, and refused as memory.set refuses a
    write's label. `_write_revision` joins it with the label of the head it writes over
    (`write.revised_label`), and the join holds for the head the version lands over: the
    insert refuses a head that moved since (`expected_heads`, under Postgres
    `heads_unchanged`). A revision that sends none keeps the row's label and reads no run
    record."""
    if _sends_content(input):
        input._label = await revision_label(input.org, existing, drawn_from=drawn_from)


def _count_labelled(
    input: MemoryUpdateInput | MemoryUpdateByIdInput, out: MemoryUpdateByIdOutput, op: str
) -> None:
    """Count a revision its writer's label computed once it stored its row, as memory.set
    counts a stored write by what its label rests on (`labels.count_stored`); a replay
    stored nothing."""
    if input._label is not None and out.updated and not out.idempotent_replay:
        labels.count_stored(op, input._label)


def _no_live_row() -> MemoryUpdateByIdOutput:
    """memory.update_by_id's answer for an id whose namespace the caller writes and that
    names no live row there, and for one whose lookup found no namespace the caller writes
    it in. It is the answer for an id no namespace holds, so the call's ledger row names
    no namespace either and the answer carries no `mirrored` mark
    (`request_work.drop_row_namespace`)."""
    request_work.drop_row_namespace()
    return MemoryUpdateByIdOutput(updated=False)


async def revise_fetched_row(
    input: MemoryUpdateByIdInput,
    existing: MemoryRow,
    *,
    op: str,
    labelled: bool,
    drawn_from: Mapping[str, Any] | None = None,
) -> MemoryUpdateByIdOutput:
    """memory.update_by_id's write of `input` over `existing`, a head its caller read,
    authorized and decided the revision on: the whole revision path (lock, expiry,
    `if_match_sha256`, conflict check, blacklist, review commit check, audit), refused
    (409 PRECONDITION_FAILED) when the head read under the key's lock is another version,
    and for a revision memory.set writes (`_revise_apart`) 503 when the version it is
    served under its lock is another (`MemorySetInput._revises`). The request itself
    carried no value: one that `input` holds came from the store. `labelled`: the caller
    writes text of its own (an accepted change request's), so the revision takes the
    caller's label joined with the row's, refused, handed to memory.set and counted under
    `op` as memory.update_by_id's is (`_label_revision`); otherwise
    (memory.apply_everywhere's tags, which add no text) it keeps the row's label.
    `drawn_from`: the stored label of what the text came from (an accepted change request's
    ask, `write.revision_label`), joined to a `labelled` revision's."""
    from server.memory.app.id_namespace import refuse_wildcard_row

    refuse_wildcard_row(existing.namespace)
    with _value_carried(False):
        return await _update_live_row(
            input,
            existing,
            get_client(),
            op=op,
            if_match_version=existing.version,
            labelled=labelled,
            drawn_from=drawn_from,
        )


@contextmanager
def _value_carried(carried: bool) -> Iterator[None]:
    """A required suite's refusal of a revision whose request carried the new value
    names the hash of a `high` row too: the caller sent that text."""
    try:
        yield
    except ChecksRequiredError as e:
        if carried:
            e.mark_value_carried()
        raise


async def revise_as_pipeline(
    org: str,
    namespace: str,
    memory_id: str,
    value: str,
    *,
    at_key: KeyInNamespace,
    if_match_sha256: str,
    if_match_files: Sequence[str],
    if_match_version: int | None = None,
    files: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    owed_ok: bool = False,
) -> MemoryUpdateByIdOutput:
    """Revise the writer and key a Loom pipeline read in this namespace.
    The pipeline has no caller to authorize. Its inputs must still match the head's
    hash, files and any version supplied, or the write fails with 409 PRECONDITION_FAILED.
    An adoption supplies the version because it replaces the row's tags. It keeps the
    row's cap and replaces `files` and `tags` when supplied. The write requires an
    active head that nobody stands behind (`_refuse_stood_behind`). It changes only
    this row and retires no other row at the same key. It fails with 409 if it would
    mark a duplicate, flag or retire a peer, or, unless `owed_ok`, queue a pair for
    the conflict resolver (`_refuse_unsettled`). With
    `owed_ok` (an extraction adopting an undecided memory a user decided) a `clear`
    revision that owes the resolver a judgement is written with its owed mark, so the
    resolver judges it as any decided write. The version stays its writer's row and is
    never promoted (`_writer_columns`); the audit row names the enclosing `pipeline_actor`."""
    import server.memory.store as memory_repo

    existing = await memory_repo.get_by_id(
        memory_id,
        org=org,
        namespace=namespace,
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
        at_key=at_key,
    )
    if existing is None:
        return MemoryUpdateByIdOutput(updated=False)
    input = MemoryUpdateByIdInput(
        org=org,
        memory_id=memory_id,
        value=value,
        if_match_sha256=if_match_sha256,
        char_limit=existing.char_limit,  # None would drop the row's cap
        tags=list(tags) if tags is not None else None,
    )
    return await _update_live_row(
        input,
        existing,
        get_client(),
        op="memory.update_by_id",
        pipeline=True,
        if_match_version=if_match_version,
        if_match_files=if_match_files,
        files=files,
        owed_ok=owed_ok,
    )


async def handle_memory_update(input: MemoryUpdateInput) -> MemoryUpdateOutput:
    """Update a memory addressed by (namespace, memory_key) — the operation
    for "the fact changed or got more specific".

    The key is resolved namespace-wide unless the caller narrows it with
    agent / user_id / session_id: a caller who just read the key through
    search or ask holds the key, not the identity tuple the writer used.
    One live row → the same code path as update_by_id. No row → updated=False,
    reason="not_found". Several rows → 409 AMBIGUOUS_KEY listing them.
    """
    import server.memory.store as memory_repo

    ch = get_client()
    candidates = await live_rows_for_key(input, ch)
    if not candidates:
        return MemoryUpdateOutput(updated=False, memory_key=input.memory_key, reason="not_found")
    if len(candidates) > 1:
        raise ambiguous_key(input.memory_key, input.namespace, candidates)
    memory_id = str(candidates[0]["memory_id"])
    existing = await memory_repo.get_by_id(
        memory_id,
        org=input.org,
        namespace=str(candidates[0]["namespace"]),
        at_key=candidate_key(candidates[0], input.memory_key),
        fresh=True,
        strong=True,  # always — the head feeds a write
        scope=WHOLE_NAMESPACE,
    )
    if existing is None:
        return MemoryUpdateOutput(updated=False, memory_key=input.memory_key, reason="not_found")
    assert_own_row(existing, op="memory.update")
    (noted,) = await write_notes.for_writes(input.org, input.namespace, [_stated(input, existing)])
    notes, input._types = noted.notes, noted.types
    with _value_carried(input.value is not None):
        try:
            out = await _update_live_row(input, existing, ch, op="memory.update", labelled=True)
        except ContendedBeforeCommitError as e:
            # No version is in and nothing above this point writes (the handler has only
            # read the key's rows), so the same call can be sent again.
            e.extra["retryable"] = True
            raise
    return MemoryUpdateOutput(
        updated=out.updated,
        memory_id=memory_id,
        memory_key=existing.memory_key,
        new_version=out.new_version,
        content_sha256=out.content_sha256,
        conflict_verdict=out.conflict_verdict,
        conflict_peers=out.conflict_peers,
        duplicate_of=out.duplicate_of,
        idempotent_replay=out.idempotent_replay,
        ontology_notes=write_notes.answered(notes) if notes and out._states_facts else [],
    )


def ambiguous_key(
    memory_key: str,
    namespace: str,
    candidates: Sequence[dict[str, Any]],
    *,
    narrow: str = (
        "pass a named agent/user_id/session_id to narrow it "
        '("-" does not narrow, nor "*" for agent)'
    ),
    other: str = ", or memory.update_by_id with one of the ids",
) -> HTTPException:
    """409 AMBIGUOUS_KEY for a key live under several identity tuples, listing them.
    `narrow`: the message's way out by key; `other`: its way out by id, "" for an op that has
    none."""
    rows = [
        MemoryUpdateCandidate(
            memory_id=str(r["memory_id"]),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or ""),
            session_id=str(r.get("session_id") or ""),
            version=int(r.get("version") or 0),
            status=str(r.get("status") or ""),
        )
        for r in candidates
    ]
    return HTTPException(
        status_code=409,
        detail={
            "code": "AMBIGUOUS_KEY",
            "message": (
                f"memory_key {memory_key!r} is live under "
                f"{len(rows)} identity tuples in namespace "
                f"{namespace!r}; {narrow}{other}"
            ),
            "memory_key": memory_key,
            "candidates": [c.model_dump() for c in rows],
        },
    )


def candidate_key(candidate: Mapping[str, Any], memory_key: str) -> KeyInNamespace:
    """The exact writer and key chosen from `live_rows_for_key`. A restore can
    leave the same ID under several writers and keys in one namespace."""
    return key_in_namespace({**candidate, "memory_key": memory_key})


async def live_rows_for_key(
    input: MemoryUpdateInput | MemoryAmendInput, ch: Any
) -> list[dict[str, Any]]:
    """Live (not tombstoned, not superseded) rows carrying `memory_key`
    under the namespace, newest version first, narrowed by whichever
    identity fields the caller supplied. Expired rows are included: the
    update path answers 409 EXPIRED with a revive hint for them. A row the
    caller's label scope leaves out is not a candidate: the read by id that
    follows answers it as missing, so it neither makes the key ambiguous nor
    is named in the 409."""
    # "-" means unset, and "*" too for agent, as in memory.ask.
    narrowing = {
        "agent": named(input.agent, wildcard=True),
        "user_id": named(input.user_id),
        "session_id": named(input.session_id),
    }
    if pg.enabled():
        # A new key can be committed before its ClickHouse projection is published.
        return await pg_memory.update_key_candidates(
            input.org,
            input.namespace,
            input.memory_key,
            scope=request_scope(),
            agent=narrowing["agent"],
            user_id=narrowing["user_id"],
            session_id=narrowing["session_id"],
        )
    params: dict[str, Any] = {"org": input.org, "key": input.memory_key}
    where = [
        "org = {org:String}",
        await label_scope.where(
            params,
            org=input.org,
            targets=[input.namespace],
            table="loom.memory",
            requested=False,
        ),
        "memory_key = {key:String}",
        "tombstoned_at IS NULL",
        "status IN ('active', 'duplicate', 'conflicted')",
    ]
    for col, val in narrowing.items():
        if val is not None:
            where.append(f"{col} = {{{col}:String}}")
            params[col] = val
    sql = f"""
        SELECT memory_id, namespace, agent, user_id, session_id, version, status
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        ORDER BY version DESC
        LIMIT 10
        """
    rows = await ch.query_all(sql, params=params)
    if not rows:
        # A key written moments ago can be missing on a lagging replica, which would answer
        # 200 updated:false. One sequentially consistent retry on a miss.
        from server.memory.store import _SEQUENTIAL, read_your_writes_enabled

        if read_your_writes_enabled():
            rows = await ch.query_all(sql.rstrip() + "\n        " + _SEQUENTIAL, params=params)
    return list(rows or [])


def _update_embedding_row(
    existing: Any,
    memory_row: dict[str, Any],
    embedder: Any,
    embedding: list[float],
    key_embedding: list[float],
    *,
    has_key: bool,
    conflict_checked_at: Any = None,
) -> dict[str, Any]:
    """The loom.memory_embeddings row mirroring an update's version row `memory_row`.

    Each column the version row decides (value, run, confidence, tags, concepts, status,
    provenance, attestation) is read from it; the rest are carried from `existing`, else
    FINAL surfaces zeroed columns over the prior real values."""
    import server.memory.store as memory_repo
    from server.memory.domain.trust import CONFIRMED_STATES, verification_state

    return memory_repo.build_embedding_row(
        org=memory_row["org"],
        namespace=existing.namespace,
        agent=existing.agent,
        user_id=existing.user_id,
        session_id=existing.session_id,
        run_id=memory_row["run_id"],
        memory_key=existing.memory_key,
        memory_type=existing.memory_type,
        scope="private",
        content_excerpt=build_excerpt(memory_row["value"], memory_key=existing.memory_key),
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        embedding=embedding,
        memory_key_embedding=key_embedding,
        memory_key_embedding_dim=embedder.dim if has_key else 0,
        confidence=float(memory_row["confidence"]),
        tombstoned_at=None,
        created_at=naive_utc_now(),
        valid_at=getattr(existing, "valid_at", None),
        valid_to=getattr(existing, "valid_to", None),
        expires_at=getattr(existing, "expires_at", None),
        tags=memory_row["tags"],
        entities=list(memory_row["entities"]),
        files=list(getattr(existing, "files", None) or []),
        concepts=memory_row["concepts"],
        applies_when=memory_row.get("applies_when") or [],
        temporal_anchor=getattr(existing, "temporal_anchor", None),
        temporal_confidence=getattr(existing, "temporal_confidence", 0.0),
        reinforcement_count=getattr(existing, "reinforcement_count", 1),
        last_reinforced_at=getattr(existing, "last_reinforced_at", None),
        source_resource_id=memory_row["source_resource_id"] or "",
        mentioned_at=getattr(existing, "mentioned_at", None),
        invalid_at=getattr(existing, "invalid_at", None),
        # The version row's status (a verdict's, else the row's own: a conflicted row edited
        # without a check stays conflicted in search), its provenance class (memory.ask's
        # unverified-external filter and the trust term read it here) and whether its
        # attestation still binds the new hash.
        status=memory_row["status"],
        source_class=memory_row["source_class"] or "",
        # The version row's: a newer write's retire or fence outranks a late vector.
        version=int(memory_row["version"]),
        verified=int(
            verification_state(
                memory_row["verified_by"],
                memory_row["verified_sha256"],
                memory_row["content_sha256"],
            )
            in CONFIRMED_STATES
        ),
        # The conflict resolver's owed mark when the check asks it to look.
        conflict_checked_at=conflict_checked_at,
        **label_scope.carried(memory_row, label_scope.DEPENDENT_COLUMNS),
        content_sha256=str(memory_row["content_sha256"] or ""),
    )


def _refuse_unrevisable(input: Any, existing: MemoryRow, *, op: str) -> None:
    """The checks a revision of `existing` runs before it reads or writes anything more: a
    kind's or a decision's row stored in a derived shadow, which a previous build or a
    memory.consolidate summary stored there (`labels.refuse_kind_row_in_shadow`, the
    revision's tags judged), a lock on its value, an expired row revised without `revive`,
    a stale hash precondition."""
    tags = _revised_tags(input, existing)
    labels.refuse_kind_row_in_shadow(op, existing.namespace, existing.memory_type, tags)
    _lock.assert_unlocked(existing, "value", op=op)
    _refuse_blind_revival(input, existing)
    check_update_precondition(input, existing)


def _refuse_blind_revival(input: Any, existing: MemoryRow) -> None:
    """An expired fact is not edited by accident: the read filter already hides it from
    get/search, so a blind update would revive it silently. `revive=True` says so out
    loud and clears the expiry."""
    _expired_at = getattr(existing, "expires_at", None)
    if _expired_at is None or _expired_at > naive_utc_now():
        return
    if not input.revive:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "EXPIRED",
                "message": (
                    f"memory {existing.memory_key!r} expired at "
                    f"{_expired_at.isoformat()}Z (on_expire="
                    f"{getattr(existing, 'on_expire', '') or 'tombstone'}); pass "
                    "revive=true to update it and clear the expiry, or leave it "
                    "to the expiry sweep"
                ),
                "memory_key": existing.memory_key,
                "memory_id": str(existing.memory_id),
                "expires_at": _expired_at.isoformat(),
                "on_expire": getattr(existing, "on_expire", "") or "",
            },
        )


def check_update_precondition(input: Any, existing: MemoryRow) -> None:
    """Optimistic concurrency: the live row's hash must match before accepting."""
    if not input.if_match_sha256:
        return
    current_sha = served_content_sha256(existing.value)
    if current_sha != input.if_match_sha256:
        raise stale_hash_refusal(existing, current_sha)


def _revision_entities(
    sent: Sequence[str] | None, existing: MemoryRow, new_value: Any, new_sha: str, high: bool
) -> list[str] | None:
    """`revision_entities` for a revision of `existing` that sent the entities `sent`
    and leaves the row 'high' or not."""
    changed = new_sha != existing.content_sha256
    return revision_entities(sent, existing.entities, new_value if changed else None, high=high)


async def _revised_edges(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    new_value: Any,
    new_sha: str,
    sensitivity: str,
    entities: Sequence[str] | None,
    declared: bool,
    *,
    op: str,
    ch: Any,
) -> None:
    """The edges of a revision's new value: the pairs of its `entities` (the list it
    `declared`, or the row's that the value still names) and, unless it declared them,
    of the names mined from the value. An unchanged value is observed once: entities
    sent for it add only the pairs the row does not link at it yet. A 'high' row keeps
    only its declared entities' edges, so what any value's text gave the graph goes,
    after the response; so do the links of an unchanged value to the pairs the entities
    declared for it do not make."""
    revalued = new_sha != existing.content_sha256
    graph_write_marks.note_revision(existing, memory_row, new_sha)
    if revalued or entities is not None:
        await project_revised_edges(
            memory_row,
            new_value,
            op=op,
            ch=ch,
            entities=entities,
            declared=declared,
            same_value=not revalued,
        )
    scope = ProjectionScope(
        org=existing.org,
        namespace=existing.namespace,
        agent=str(existing.agent),
        user_id=str(existing.user_id),
    )
    memory_id, version = str(existing.memory_id), int(memory_row["version"])
    if sensitivity == "high":
        if owes_undeclared_drop(existing, declared_entities(memory_row.get("entities"))):
            await drop_undeclared_edges_beside(scope, {memory_id: version}, op=op)
    elif declared and not revalued:
        drop_redeclared_edges_beside(scope, memory_id, new_sha, version, op=op)


async def update_sensitivity(
    existing: MemoryRow, serialized_value: str, tags: list[str], *, held: bool = False
) -> tuple[str, list[str]]:
    """(the revised row's sensitivity, its tags with the `sensitivity:` tag): the
    level memory.set would give the new value (autodetected when the setting is on),
    never below the row's own label, which a `held` row keeps as it is."""
    from server.memory.app.sensitivity_level import decoded_text, resolve_level
    from server.memory.domain.sensitivity import max_sensitivity, sensitivity_tags

    level = existing.sensitivity
    if not held:
        found = await resolve_level("", await decoded_text(serialized_value))
        level = max_sensitivity([level, found])
    return level, [*tags, *sensitivity_tags(level, tags)]


def revised_tags(tags: Iterable[Any]) -> list[str]:
    """`tags` as a revision stores them: trimmed, lowercased, the empty ones dropped."""
    return [str(t).strip().lower() for t in tags if str(t).strip()]


def _revised_tags(input: Any, existing: MemoryRow) -> list[str]:
    """The revision's tags; the row's own when the input leaves them None. New tags keep
    the head's reserved tags (kind status, set-aside and decision people, `carry_state`), in
    their case."""
    if input.tags is None:
        return list(existing.tags or [])
    return carry_state(revised_tags(input.tags), existing.tags or ())


def _revised_fields(input: Any, existing: MemoryRow) -> tuple[Any, str, str, list[str], list[str]]:
    """The revision's value (serialized and hashed), tags and concepts; a field
    the input leaves None keeps the row's own. Raises the 422 of a write where the value
    to keep is a string the row does not hold (`serves_unread_text`)."""
    # A tags/concepts-only rewrite keeps the value; the row is still
    # re-emitted whole (never an in-place ALTER).
    if input.value is None and serves_unread_text(existing):
        raise nested_value_refusal()
    new_value = existing.value if input.value is None else input.value
    serialized_value = json.dumps(new_value)
    new_sha = _content_sha256(new_value)
    new_tags = _revised_tags(input, existing)
    new_concepts = (
        list(getattr(existing, "concepts", None) or [])
        if input.concepts is None
        else [str(c).strip() for c in input.concepts if str(c).strip()]
    )
    return new_value, serialized_value, new_sha, new_tags, new_concepts


def _said_of_old_value(input: Any) -> dict[str, Any]:
    """The columns a new value clears: it is not the redacted one, nor the one a
    rejection's reason was about."""
    if input.value is None:
        return {}
    return {"redacted_at": None, "redaction_reason": "", "rejection_reason": ""}


def enforce_char_limit(char_limit: int | None, serialized_value: str) -> None:
    # Server-enforced char cap (None = no cap). Callers preserving an
    # existing cap read the row's char_limit first and pass it back.
    if char_limit is not None and len(serialized_value) > char_limit:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CHAR_LIMIT_EXCEEDED",
                "message": (
                    f"value length {len(serialized_value)} exceeds char_limit {char_limit}"
                ),
                "value_length": len(serialized_value),
                "char_limit": char_limit,
            },
        )


async def row_verdict(
    row: MemoryRow | Mapping[str, Any],
    *,
    serialized_value: str,
    tags: Sequence[str],
    embedding: list[float],
    cfg_task: Any,
    op: str,
    undecided: bool,
    ended: bool,
    new_valid_at: datetime | None = None,
) -> Any:
    """The semantic conflict check memory.set runs, on the value a version of `row` will
    hold and against peers of the scope key its `tags` give it (an apply-everywhere is
    judged against everywhere rows); a pinned contradiction raises before the version is
    written. `ended`: that version is past its end (`past_end`), so it reads no peer and is
    clear. `new_valid_at` dates the value against its peers' (`conflict_date`); without it
    the value is the newest statement.

    Under the Postgres authority no commit checks this verdict again, as memory.set's
    and a batch's commits do, so ClickHouse first holds every revision the namespace
    committed before the check (`wait_searchable`, PROJECTION_BEHIND past
    LOOM_PG_PROJECTION_WAIT_MS), read with sequential consistency as memory.set reads
    its peers: those peers' vectors agree with the heads the check reads, except a parked
    revision's, on self-managed replicas an unconfirmed one's, and one whose vectors follow
    its answer, which ClickHouse lacks until its writer's step inserts its document."""
    from server.core.ch import sequential_reads
    from server.memory.app import pg_admission
    from server.memory.app.conflicts import check_on_commit
    from server.memory.domain.conflicts import APPEND_ONLY_POLICY
    from server.memory.domain.memory_types import judged_alone
    from server.observability.otel import traced

    cfg = await cfg_task
    # The peers are the target's and the derived shadow rows the request reads, as
    # memory.set judges a write: never a shadow row it may not read.
    org, namespace = str(row_field(row, "org")), target_of(str(row_field(row, "namespace")))
    memory_type = str(row_field(row, "memory_type"))
    # A row with no vector, past its end, of a type judged alone or in an append_only
    # namespace reads no peer.
    waits = (
        pg.enabled()
        and bool(embedding)
        and not ended
        and not judged_alone(row)
        and cfg.policy != APPEND_ONLY_POLICY
    )
    if waits:
        through = await pg_memory.generation(org, namespace)
        try:
            await pg_admission.wait_searchable(org, namespace, through)
        except pg_admission.ProjectionBehindError as e:
            # Nothing is written yet: the same call can be sent again.
            e.extra["retryable"] = True
            raise
    with (
        traced("conflicts.check_on_commit", memory_type=memory_type, op=op),
        sequential_reads() if waits else nullcontext(),
    ):
        conflict_result = await check_on_commit(
            org=org,
            namespace=namespace,
            agent=row_field(row, "agent"),
            memory_type=memory_type,
            memory_key=row_field(row, "memory_key"),
            new_value=serialized_value,
            new_embedding=embedding,
            new_user_id=row_field(row, "user_id"),
            new_valid_at=new_valid_at,
            write_scope=fact_scope.scope_key(tags, row_field(row, "session_id")),
            write_tags=tags,
            undecided=undecided,
            ended=ended,
            # A revision of one key is not a correction of another subject, and a
            # `reverts` verdict would refuse the update.
            subject_peers=False,
            **cfg.check_kwargs(),
        )
    if conflict_result.verdict == "rejected":
        raise pinned_peer_refusal(
            conflict_result,
            memory_key=row_field(row, "memory_key"),
            memory_id=str(row_field(row, "memory_id")),
        )
    return conflict_result


def status_columns(conflict_result: Any) -> tuple[str, dict[str, Any]]:
    """The duplicate_of id and the status columns the verdict gives the new
    version.

    A checked value that came back clear (or refines) resets a stale
    `conflicted` / `duplicate` mark from the OLD value: the peers it was
    flagged against were about text this version no longer holds. A
    restatement of another row (`merge`) is written as a duplicate of it — the
    caller addressed this row on purpose, so unlike memory.set the write is
    not skipped."""
    duplicate_of_id = ""
    status_cols: dict[str, Any] = {}
    if conflict_result is not None:
        if conflict_result.verdict == "duplicate":
            duplicate_of_id = conflict_result.duplicate_of_id or ""
        elif conflict_result.verdict == "merge":
            duplicate_of_id = conflict_result.existing_memory_id or ""
        if duplicate_of_id:
            status_cols = {"status": "duplicate", "duplicate_of": duplicate_of_id}
        elif conflict_result.verdict in ("clear", "refines", "conflict"):
            # `conflict` is stamped after the write by mark_peers_conflicted,
            # exactly as memory.set does; start from a clean row.
            status_cols = {"status": "active", "duplicate_of": "", "conflict_with": []}
    return duplicate_of_id, status_cols


async def _writer_columns(
    existing: MemoryRow, pipeline: bool, evidence_class: str | None
) -> dict[str, str]:
    """The columns that say who wrote a revision of `existing` and under which request:
    its `actor`, a caller's `client_op_id` and the `evidence_class` it sends (None, as
    memory.update's input, which has no such field, keeps the row's:
    `stored_evidence_class`), and a pipeline's `source_class`.

    A caller's version is the reviser's, not the original writer's, keeps the row's
    class, and records the request's idempotency key (`idempotency.client_op_id`, "" for
    none). A pipeline's records no key; it stays its writer's row (a member still revises
    and deletes the rule they wrote) and is never promoted: what its writer asserted
    becomes `derived`, since the text is no longer what they stated, and every other
    class is kept, so an `external` row stays on probation."""
    if not pipeline:
        evidence = await app_provenance.stored_evidence_class(evidence_class)
        return {
            "actor": app_provenance.writer_actor(fallback=existing.actor),
            "client_op_id": idempotency.client_op_id(),
            **({} if evidence is None else {"evidence_class": evidence}),
        }
    source_class = "derived" if existing.source_class == "asserted" else existing.source_class
    return {"actor": str(existing.actor or ""), "source_class": str(source_class or "")}


def _revised_trace(existing: MemoryRow, new_value: Any) -> dict[str, str]:
    """The `source_trace` of a revision that holds another text than `existing`: the
    row's, less the marker of a copy rule's run or of an accepted plan, which says who
    wrote the text. A revision that keeps the text carries the row's trace, as the
    builder does."""
    if new_value == existing.value:
        return {}
    return {"source_trace": copied_trace(existing.source_trace)}


def _saved_support(input: Any, existing: MemoryRow, pipeline: bool) -> dict[str, str]:
    """What a caller's save of the text of a row graded `cited` resets: the grade, the
    stored citations and the source they name, as a `memory.set` revision does. The
    person who saves the text stands behind it without the old source, also when the
    text is unchanged. A revision that names no value keeps them, and so does a
    pipeline's, which nobody asked for."""
    if pipeline or input.value is None or existing.grounding != CITED:
        return {}
    return {"grounding": "", "evidence": "", "source_resource_id": ""}


def _refuse_stood_behind(head: MemoryRow) -> None:
    """A pipeline's revision is refused over the head read under the key's lock when
    someone stands behind its text or the row is not `active`. Pinning, memory.verify
    and a status change leave the content hash as the pipeline read it, so
    `if_match_sha256` still matches: a revision would leave a fresh attestation stale,
    write a retired row back as `active`, or drop a `conflicted` row's flag while its
    peer keeps its side."""
    attested = attests(head.verified_by, head.verified_sha256, row_content_sha256(head))
    if head.pinned or attested or head.status != "active":
        raise PreconditionFailedError("the memory is pinned, attested or not active")


def _refuse_refiled(head: MemoryRow, read: Sequence[str]) -> None:
    """A pipeline's revision is refused over the head read under the key's lock when its
    `files` are not those the pipeline `read`. A write that keeps the text changes them
    under the same content hash: what the pipeline made from them (the memory's code
    links) would be of another head, and the `files` it gives would replace the
    writer's."""
    if sorted(str(f) for f in head.files or []) != sorted(read):
        raise PreconditionFailedError("the memory's files changed")


def _refuse_unsettled(
    conflict_result: Any, mark: datetime | None, *, owed_ok: bool = False
) -> None:
    """A pipeline's revision changes its own row alone. Refused before anything is
    written where a caller's would do more: a verdict other than `clear` marks the row
    a duplicate or flags or retires a peer, and `mark` queues the pair for the conflict
    resolver, which may retire the older of the two. With `owed_ok` the mark is no
    refusal: the version is written carrying it. No check ran: nothing to settle."""
    clear = conflict_result is None or conflict_result.verdict == "clear"
    if not clear or (mark is not None and not owed_ok):
        raise PreconditionFailedError("the revised text is close to another memory's")


def _revision_run_id(input: Any, existing: MemoryRow) -> str:
    """A revision made under a run carries that run on its version row (the `acted` fold joins
    the run's writes to what the run was shown); a caller naming no run keeps the row's own."""
    revision_run_id = named(str(getattr(input, "run_id", "") or "").strip())
    return revision_run_id or str(getattr(existing, "run_id", "-") or "-")


async def land_verdict(
    row: MemoryRow | Mapping[str, Any],
    conflict_result: Any,
    ch: Any,
    follows: list[Follow],
) -> Any:
    """Post-write, as memory.set: a conflict flags both sides (the new version
    exists, so the cross-link resolves); a templated substitution supersedes the
    rows it replaces. Returns the verdict that landed: `clear`
    when the mark flagged nothing (no peer, or the new row, was left live)."""
    from server.observability.otel import traced

    org, namespace = str(row_field(row, "org")), str(row_field(row, "namespace"))
    memory_id = str(row_field(row, "memory_id"))
    if conflict_result is not None and conflict_result.verdict == "conflict":
        from server.memory.app.conflicts import mark_peers_conflicted

        with traced("conflicts.mark_peers", peers=len(conflict_result.peers)):
            landed = await mark_peers_conflicted(
                org=org,
                new_memory_id=memory_id,
                peer_ids=[p.memory_id for p in conflict_result.peers],
                namespace=namespace,
            )
        if landed != "conflict":
            # Every peer, or the new row itself, retired before the mark:
            # nothing was flagged.
            conflict_result = replace(conflict_result, verdict="clear", peers=[])
    elif (
        conflict_result is not None
        and conflict_result.verdict == "refines"
        and conflict_result.refined_peers
    ):
        from server.memory.app.conflicts import apply_refines
        from server.memory.domain.conflicts import refused_refines

        refused: list[str] = []
        with traced("conflicts.apply_refines", peers=len(conflict_result.refined_peers)):
            await apply_refines(
                org=org,
                namespace=namespace,
                new_memory_id=memory_id,
                new_memory_key=row_field(row, "memory_key"),
                refined_peers=conflict_result.refined_peers,
                ch=ch,
                follows=follows,
                refused=refused,
            )
        conflict_result = refused_refines(conflict_result, refused)
    return conflict_result


async def _update_live_row(
    input: Any,
    existing: MemoryRow,
    ch: Any,
    *,
    op: str,
    pipeline: bool = False,
    if_match_files: Sequence[str] = (),
    files: Sequence[str] | None = None,
    owed_ok: bool = False,
    if_match_version: int | None = None,
    own_actor: str = "",
    shared: share.Share | None = None,
    labelled: bool = False,
    drawn_from: Mapping[str, Any] | None = None,
) -> MemoryUpdateByIdOutput:
    """A conditional update re-reads the head under the key's write lock, and a
    pipeline's (always conditional) is refused there over a head it may not revise, or
    whose `files` are not `if_match_files`. With `if_match_version` a revision since
    the caller's read refuses the update, even a change to tags alone that keeps
    the content hash. `owed_ok`: as `revise_as_pipeline`'s; `shared`: as
    `_write_revision`'s. A resend of a keyed memory.update or memory.update_by_id answers
    the revision its key recorded (`_replayed_revision`), before any precondition that
    revision has since moved, and before the label of a wire call's revision
    (`labelled`, `_label_revision`), which its run's reads since may refuse. A caller's
    revision whose label only a row of the derived shadow carries, over a row of the
    target, is memory.set's write once the revision's own checks passed over the head
    (`_revise_apart`), outside the key's lock: memory.set takes it and holds the write to
    the version the revision read until its commit, refusing 503 over any other or none. A
    stored revision is counted by what its label rests on (`_count_labelled`), memory.set's
    by memory.set."""
    if (bound := idempotency.row_key()) and not pipeline:
        replayed = await _replayed_revision(existing, bound, op=op)
        if replayed is not None:
            return replayed
    if labelled:
        await _label_revision(input, existing, drawn_from)
    try:
        out = await _revise_head(
            input,
            existing,
            ch,
            op=op,
            pipeline=pipeline,
            if_match_files=if_match_files,
            files=files,
            owed_ok=owed_ok,
            if_match_version=if_match_version,
            own_actor=own_actor,
            shared=shared,
        )
    except StoredApart as apart:
        return await _revise_apart(input, apart.row, op=op)
    if labelled:  # a revision its handler labelled (`_label_revision`)
        _count_labelled(input, out, op)
    return out


async def _revise_head(
    input: Any,
    existing: MemoryRow,
    ch: Any,
    *,
    op: str,
    pipeline: bool,
    if_match_files: Sequence[str],
    files: Sequence[str] | None,
    owed_ok: bool,
    if_match_version: int | None,
    own_actor: str,
    shared: share.Share | None,
) -> MemoryUpdateByIdOutput:
    """`_update_live_row`'s write of the revision over `existing`, or for a conditional
    one over the head it reads again under the key's write lock."""
    if not input.if_match_sha256 and if_match_version is None:
        with review_policy.known():
            return await _write_revision(
                input, existing, ch, op=op, pipeline=pipeline, shared=shared
            )
    import server.memory.store as memory_repo

    async with key_write_lock.key_write_locks.hold(
        input.org,
        existing.namespace,
        existing.agent,
        existing.user_id,
        existing.session_id,
        existing.memory_key,
    ):
        head = await memory_repo.get_by_id(
            str(existing.memory_id),
            org=input.org,
            namespace=existing.namespace,
            at_key=key_in_namespace(existing),
            fresh=True,
            strong=True,
            scope=WHOLE_NAMESPACE,
            own_actor=own_actor,
        )
        if head is None or head.namespace != existing.namespace:
            return MemoryUpdateByIdOutput(updated=False)
        if if_match_version is not None and head.version != if_match_version:
            raise PreconditionFailedError(
                "the memory changed since it was read",
                # A refusal leaves no audit row, so it carries no hash of a `high` row.
                current_sha256=""
                if head.sensitivity == "high"
                else served_content_sha256(head.value),
            )
        if pipeline:
            _refuse_stood_behind(head)
            _refuse_refiled(head, if_match_files)
        with review_policy.known():
            return await _write_revision(
                input,
                head,
                ch,
                op=op,
                pipeline=pipeline,
                files=files,
                owed_ok=owed_ok,
                shared=shared,
            )


async def _replayed_revision(
    existing: MemoryRow, bound: tuple[str, str], *, op: str
) -> MemoryUpdateByIdOutput | None:
    """Under ClickHouse, for a keyed write whose stored answer was not found: the answer
    of the revision of `existing`'s memory that an earlier send of the key wrote within
    the key's lifetime (`idempotent_replay: committed`), so the resend writes nothing and
    is answered as a replay. `bound` is the (key, body hash) this send would record: a
    revision the key recorded with another body refuses the send (409
    IDEMPOTENT_CONFLICT). None when the key wrote no revision; a history that cannot
    answer refuses the send (503 BACKEND_UNAVAILABLE), since the write may have applied."""
    import server.memory.store as memory_repo

    key, body_hash = bound
    since = time.time_ns() - idempotency.TTL // timedelta(microseconds=1) * 1_000
    try:
        prior = await memory_repo.revision_by_client_op(existing, key, since=since)
    except Exception as e:  # noqa: BLE001 — an unread history refuses: the write may have applied
        log.warning("idempotency: the keyed revision could not be read: %s", error_summary(e))
        idempotency.note(op, "refused")
        raise idempotency.unanswered() from None
    if prior is None:
        return None
    version, content_sha256, recorded_hash = prior
    if recorded_hash != body_hash:
        idempotency.note(op, "conflict")
        raise IdempotentConflictError(idempotency.CONFLICT_MESSAGE)
    idempotency.note(op, "committed")
    request_work.mark_replayed()  # the transports mark the answer a replay; billed once
    return MemoryUpdateByIdOutput(
        updated=True,
        new_version=version,
        content_sha256=content_sha256,
        idempotent_replay="committed",
    )


async def _revise_apart(
    input: MemoryUpdateInput | MemoryUpdateByIdInput, row: MemoryRow, *, op: str
) -> MemoryUpdateByIdOutput:
    """A caller's revision of `row`, a row of its target, whose label only a row of the
    derived shadow carries (`write.StoredApart`), after the revision's own checks passed
    over `row`: memory.set's write of the revised row (`_apart_input`), as `op`, so it is
    stored as memory.set stores the same text, in the shadow under the row's memory id,
    with the row superseded there, its search documents, conflict check, refused-value and
    review checks, audit row under `op`, and the request's idempotency key, and answered
    in the revision's shape (`_apart_answer`). memory.set holds the key's write lock from
    its read, checks `if_match_sha256` again over the version it is served, refuses 503
    `ContendedBeforeCommitError` when that version is not `row`, and holds its commit to
    the heads it read (`MemorySetInput._revises`): another request's write or delete since
    the revision read `row`, which the version's unsent fields come from, stores nothing.
    Its publication is left to the commit check, which under a review rule refuses new text
    as it refuses a revision in place."""
    body = await _apart_input(input, row, op=op)
    try:
        with review_policy.require_publication():
            out = await handle_memory_set(body, op=op)
    except ChecksRequiredError as e:
        e.mark_value_carried(input.value is not None)  # a revision may send no value
        raise
    return _apart_answer(out)


async def _apart_input(
    input: MemoryUpdateInput | MemoryUpdateByIdInput, row: MemoryRow, *, op: str
) -> MemorySetInput:
    """The memory.set that writes `input`'s revision of `row`, its fields as the revision
    gives them (`_revised_fields`, `_revision_entities`): under the row's key and identity
    in its target, with the writer's label (`_label`), the row's validity, resource id,
    pin and trace, the sensitivity a revision gives it, the revision's tags as sent
    (`_states_scope`), concepts, `char_limit` (None drops the cap), confidence, run and
    evidence class, `if_match_sha256`, and `revive` as `clear_expiry`; it keeps the row's
    expiry otherwise and stores a restatement of another row as its duplicate, held to
    `row`, the version it read (`MemorySetInput._revises`). The columns memory.set would
    derive for itself are the ones a revision in place stores (`_apart_columns`). Raises
    the 422 of a revision that keeps a value the row does not hold (`serves_unread_text`)."""
    value, serialized, sha, tags, concepts = _revised_fields(input, row)
    held = sha == row_content_sha256(row) and protection_gate.holds(row)
    sensitivity, _ = await update_sensitivity(row, serialized, [], held=held)
    entities = _revision_entities(input.entities, row, value, sha, sensitivity == "high")
    confidence = getattr(input, "confidence", None)
    body = MemorySetInput(
        org=row.org,
        namespace=target_of(row.namespace),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        run_id=_revision_run_id(input, row),
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        value=value,
        tags=tags,
        entities=list(entities or []),
        relations=input.relations,
        entity_types=input.entity_types,
        confidence=float(row.confidence if confidence is None else confidence),
        source_trace=_revised_trace(row, value).get(
            "source_trace", carried_trace(row.source_trace)
        ),
        evidence_class=cast(
            "EvidenceClass", getattr(input, "evidence_class", None) or row.evidence_class
        ),
        source_resource_id=row.source_resource_id or "",
        valid_at=row.valid_at,
        valid_to=row.valid_to,
        pinned=bool(row.pinned),
        char_limit=input.char_limit,
        clear_expiry=input.revive,
        if_match_sha256=input.if_match_sha256,
        sensitivity=cast("Sensitivity", sensitivity),
        per_item_outcome="labelled",  # a row of the target is kept for no one
        classify=False,
        wait_for_verdict=True,
    )
    body._label, body._audited_as, body._states_scope = input._label, op, True
    body._concepts = concepts
    body._revises = (str(row.memory_id), int(row.version))
    body._kept_columns = _apart_columns(input, row, entities)
    if row.pinned:
        body._carried_pin = await app_provenance.carried_pin(row)
    return body


def _apart_columns(
    input: MemoryUpdateInput | MemoryUpdateByIdInput, row: MemoryRow, entities: list[str] | None
) -> dict[str, Any]:
    """The columns of a revision of `row` that memory.set stores as a revision in place
    stores them (`build_memory_version_row` over `row`), not as it derives them for a new
    text: the row's class (`write._stored_source`, which decides none for it), its
    reinforcement count and times, grade, evidence and files, the entities
    the revision gives (`entities`, with the "names none" mark of a list it declared
    empty, else the row's), and what a saved value of a `cited` row resets
    (`_saved_support`)."""
    return {
        "source_class": str(row.source_class or ""),
        "reinforcement_count": row.reinforcement_count,
        "last_reinforced_at": row.last_reinforced_at,
        "mentioned_at": row.mentioned_at,
        "grounding": row.grounding,
        "evidence": row.evidence,
        "files": list(row.files),
        "entities": list(row.entities)
        if entities is None
        else stored_entities(entities, declared=input.entities is not None),
        **_saved_support(input, row, pipeline=False),
    }


def _apart_answer(out: MemorySetOutput) -> MemoryUpdateByIdOutput:
    """memory.set's answer for a revision it wrote (`_revise_apart`) in the revision's
    shape: whether it stored a version, its version and hash, the conflict verdict, the
    peers it matched and the row the version duplicates, with how the row was stored
    when per-item reads attributed it (`withheld`) and whether it states its facts."""
    stored = not out.noop
    answer = MemoryUpdateByIdOutput(
        updated=stored,
        new_version=int(out.version) if stored else 0,
        content_sha256=out.content_sha256 if stored else "",
        conflict_verdict=out.conflict_verdict,
        conflict_peers=len(out.peers),
        duplicate_of=out.duplicate_of,
        withheld=out.withheld,
        withheld_from_readers=out.withheld_from_readers,
    )
    answer._states_facts = out._states_facts
    return answer


async def unserved_over(existing: MemoryRow, row: dict[str, Any]) -> tuple[MemoryRow, ...]:
    """The versions of the key the caller is not served that the commit of `row`, a caller's
    version over `existing`, judges as ones of another text (`admission.unserved`), so that
    it refuses `row` where it repeats one as it refuses any other text. Only the commit of a
    row of the derived shadow compares a text with a version the caller did not name, the
    target's, and it lets the text its head serves through, so only another text there costs
    the read of the key's versions, whatever they hold. A head that serves nothing (a
    duplicate, a superseded one) lets none through, its own included."""
    if not is_shadow(existing.namespace):
        return ()
    if suite_gate.served(existing) and served_sha256(row) == served_sha256(existing):
        return ()
    pair = await labels.key_pair(
        identity_of(existing),
        existing.memory_key,
        scope=WHOLE_NAMESPACE,
        own_actor=app_provenance.writer_actor() or "",
    )
    return pair.hidden


# Its own function: _write_revision is at the function-length gate's 50 statements.
async def _record_revision(
    memory_row: dict[str, Any],
    *,
    op: str,
    conflict_result: Any,
    duplicate_of_id: str,
    label: LabelSet | None = None,
) -> None:
    """The version row is in: its one hash-only audit row, with the fields of the label its
    writer's reads gave it (`labels.audit_fields`, none for a revision that computed none),
    then the `memory.revised` event, noted as the "webhook" budget shape when it sent
    outbox rows."""
    from server.core.logging_config import request_id_var
    from server.observability import audit

    # As memory.set records it: a version written as a duplicate says so; no check
    # ran (the row is not embedded) leaves it empty.
    verdict = conflict_result.verdict if conflict_result is not None else ""
    if duplicate_of_id:
        verdict = "duplicate"

    await audit.emit(
        event_type=op,
        org=memory_row["org"],
        namespace=memory_row["namespace"],
        # The caller, as memory.set's row names it; never the earlier writer.
        actor=app_provenance.writer_actor() or "-",
        # Ids, the hash unless the row is `high`, never the value; the verdict the write
        # was checked with.
        subject={
            "memory_key": memory_row["memory_key"],
            "memory_id": str(memory_row["memory_id"]),
            **receipt_hash(memory_row),
            **audit_label.subject_field(memory_row),
            **labels.audit_fields(label),
            "source_class": memory_row["source_class"],
            "version": memory_row["version"],
            "verdict": verdict,
        },
        request_id=request_id_var.get() or "",
    )
    if await webhooks.announce([("memory.revised", memory_row)]):
        note_budget_shape("webhook")


async def _land_revision(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    emb_rows: list[dict[str, Any]],
    policy: dict[tuple[str, str], int] | None,
    ch: Any,
    *,
    searchable: bool,
    high: bool,
    record: Callable[[], Awaitable[None]],
    op: str,
    own: bool,
    label: LabelSet | None = None,
) -> pg_lease.PublicationPending | None:
    """Write the revision over `existing`, the head it was built from, record it (`record`:
    its audit row and announcement) and fence a 'high' one. The set and removal entries of
    the `label` it stores in place of the head's are stored first (`labels.record_write`,
    503 `derivation_pending` with nothing written when that fails), as memory.set stores
    them right before its row. A head another write moved since the read refuses it with
    nothing written (503 `ADMISSION_CONTENDED`, raised as `ContendedBeforeCommitError`).
    Under Postgres a committed revision whose publication failed returns its
    PublicationPending, so the caller's follow-ups still run; any other failure raises.
    `own`: the revision is the caller's, which the request's idempotency key commits with it
    under Postgres. Once it lands, the open publication requests of a kept head are
    withdrawn (`publish_requests.withdraw_on_revision`): their holders were asked about the
    version this replaced. A revision that drops the head's kept entry, a share's
    (`share.prepare`), retires the head's links to the turns stored beside it in the shadow
    (`labels.retire_narrowed_links`) before it lands, where a retirement that fails raises
    with nothing written, and again once its row may be in, its insert or commit sent,
    whatever followed, for a capture's link written between the two
    (`labels.retire_narrowed_links_landed`); that one records a failure for repair when it
    fails or the version row is not confirmed in. A refusal before anything was written
    (`ContendedBeforeCommitError`), and under Postgres a commit that raised before it was
    confirmed, which wrote nothing unless its answer was lost (`may_have_landed`: a
    protected memory's or a moved policy's refusal), leave nothing to retire again."""
    from server.memory.app import publish_requests

    if label is not None:
        actor = app_provenance.writer_actor() or ""
        await labels.record_write(
            memory_row["org"], target_of(existing.namespace), label, actor=actor
        )
    # The revision lands over `existing`, at its identity and name.
    hidden = await labels.retire_narrowed_links(memory_row, existing, existing)
    sent = confirmed = False

    def on_sent() -> None:
        nonlocal sent
        sent = True

    def on_confirmed() -> None:
        nonlocal confirmed
        confirmed = True

    pending = None
    try:
        if pg.enabled():
            pending = await _land_committed(
                existing,
                memory_row,
                emb_rows,
                policy,
                ch,
                high=high,
                record=record,
                op=op,
                own=own,
                on_sent=on_sent,
                on_confirmed=on_confirmed,
            )
        else:
            await _land_inserted(
                existing,
                memory_row,
                emb_rows,
                ch,
                retire_vectors=not searchable,
                high=high,
                record=record,
                on_sent=on_sent,
                on_confirmed=on_confirmed,
            )
        await publish_requests.withdraw_on_revision(memory_row["org"], existing, memory_row)
    except BaseException as e:
        if isinstance(e, ContendedBeforeCommitError) or (
            pg.enabled() and not confirmed and not may_have_landed(e)
        ):
            sent = False  # refused before the row was sent, or by a commit that wrote nothing
        raise
    finally:
        if sent:
            await labels.retire_narrowed_links_landed(
                memory_row, hidden, confirmed=confirmed, op=op
            )
    return pending


async def _land_inserted(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    emb_rows: list[dict[str, Any]],
    ch: Any,
    *,
    retire_vectors: bool,
    high: bool,
    record: Callable[[], Awaitable[None]],
    on_sent: Callable[[], None],
    on_confirmed: Callable[[], None],
) -> None:
    """On ClickHouse: recorded once the version row is in, the first failure raised.
    `on_sent` is called as the version row's insert is sent, which may land whatever
    answers it, and `on_confirmed` once that insert answers, before the search document,
    the vectors or the record can fail."""
    sent = False
    inserted = False

    def on_send() -> None:
        nonlocal sent
        sent = True
        on_sent()

    def on_inserted() -> None:
        nonlocal inserted
        inserted = True
        on_confirmed()

    async def follow() -> None:
        await record()

    try:
        # Every insert runs to its end, so the fence below comes after the retire.
        try:
            done = await _insert_revision(
                existing,
                memory_row,
                emb_rows,
                ch,
                retire_vectors=retire_vectors,
                on_send=on_send,
                on_inserted=on_inserted,
            )
            for d in done:
                if isinstance(d, BaseException):
                    raise d
        finally:
            if inserted:
                await finish_followups(follow(), name="memory.update.followups")
    finally:
        if high and sent:
            # After the request's own retire, at the same version: the later insert wins the
            # tie. Even when an insert failed or the write was cancelled: the row may be in.
            await fence_high([(identity_key(existing), int(memory_row["version"]))], ch=ch)


async def _land_committed(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    emb_rows: list[dict[str, Any]],
    policy: dict[tuple[str, str], int] | None,
    ch: Any,
    *,
    high: bool,
    record: Callable[[], Awaitable[None]],
    op: str,
    own: bool,
    on_sent: Callable[[], None],
    on_confirmed: Callable[[], None],
) -> pg_lease.PublicationPending | None:
    """Under Postgres: a commit refused before it ran raises with nothing in; a committed
    revision is recorded, and the first failure after it is returned as pending. A fence
    that fails once the revision may be in is recorded, never the answer: the revision
    stands. `on_sent` is called as the commit is sent, which may land whatever answers
    it, and `on_confirmed` once it answers, before the publication or the record can
    fail."""

    def _fence() -> list[tuple[Any, int]]:
        return [(identity_key(existing), int(memory_row["version"]))] if high else []

    async with fenced_once_committed(_fence, op=op, ch=ch) as answer:
        on_sent()
        committed = await _commit_revision(existing, memory_row, emb_rows, policy, own=own)
        answer.mark_committed()
        on_confirmed()
        try:
            return await _publish_revision(committed)
        finally:
            await record()  # the revision is in, whatever its publication did


async def _insert_revision(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    emb_rows: list[dict[str, Any]],
    ch: Any,
    *,
    retire_vectors: bool,
    on_send: Callable[[], None],
    on_inserted: Callable[[], None],
) -> list[Any]:
    """On ClickHouse: the version row, its search document and, for a row no longer
    searchable (`retire_vectors`), its vectors retired at its version: each one's
    outcome. The version row goes in only over `existing`, the head it was built from:
    every column it does not set is that head's, so over another head it would bury a
    write or sit below one. A moved head raises `ContendedBeforeCommitError`, and a
    refused memory insert publishes no search document. A document whose row was deleted
    before the document was in is retired."""
    import server.memory.store as memory_repo

    try:
        await insert_memory_versions(
            [memory_row],
            ch=ch,
            expected_heads={identity_key(memory_row): existing},
            on_send=on_send,
            on_inserted=on_inserted,
        )
    except AdmissionContendedError as e:
        # The head check runs inside the key's fence, before the insert is sent.
        raise ContendedBeforeCommitError(e.message) from None
    writes: list[Awaitable[Any]] = []
    if emb_rows:
        writes.append(memory_repo.insert_embedding_rows(emb_rows, ch=ch))
    if retire_vectors:
        version = int(memory_row["version"])
        writes.append(memory_repo.tombstone_vectors_of(existing, version=version, ch=ch))
    done = [None, *await asyncio.gather(*writes, return_exceptions=True)]
    if emb_rows:
        # A deletion after the version row can have read the key's vectors before these.
        await memory_repo.retire_copies_under_unembedded_heads(emb_rows, ch=ch, sequential=True)
    return done


async def _commit_revision(
    existing: MemoryRow,
    memory_row: dict[str, Any],
    emb_rows: list[dict[str, Any]],
    policy: dict[tuple[str, str], int] | None,
    *,
    own: bool,
) -> pg_memory.Committed:
    """Under Postgres: the version row committed over the very head the write read
    (`heads_unchanged`, as `_insert_revision` checks it on ClickHouse) and the policy its
    guard ran at, owing its document (the commit decides the old vectors' retirement from
    the head it replaces). Nothing reaches ClickHouse unless it commits: a head or a
    policy that moved rolls the commit back and raises `ContendedBeforeCommitError`.
    `own`: the caller's revision, which commits the request's idempotency key with it, so
    a resend whose answer was lost replays it (`idempotency._committed_hit`)."""
    from server.memory.app import pg_admission
    from server.memory.store import pg_publish

    owed = pg_memory.SEARCH_DOC if emb_rows else 0
    try:
        committed = await pg_publish.commit(
            [memory_row],
            targets=pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW | owed,
            admission=pg_memory.Admission(
                generations=dict(policy or {}),
                recheck=pg_memory.heads_unchanged({identity_key(memory_row): existing}),
            ),
            idempotent=own,
            documents=emb_rows,
        )
    except (pg_memory.AdmissionMoved, pg_memory.HeadMoved):
        raise ContendedBeforeCommitError(
            "the memory or its policy changed during this write"
        ) from None
    for r in emb_rows:
        pg_admission.remember(identity_key(memory_row), int(r["version"]), list(r["embedding"]))
    return committed


async def _publish_revision(committed: pg_memory.Committed) -> pg_lease.PublicationPending | None:
    """A committed revision published with its search document: the failure, as pending."""
    from server.memory.store import pg_publish

    try:
        await pg_publish.publish(committed)
    except pg_lease.PublicationPending as e:
        return e
    return None


async def refuse_blacklisted(
    org: str, namespace: str, value: str
) -> dict[tuple[str, str], int] | None:
    """The blacklist guard, and under the Postgres authority the policy generations it
    ran at, captured before it: a blacklist change after the guard refuses the commit."""
    policy = await pg_memory.policy_generations(org) if pg.enabled() else None
    from server.memory.app.blacklist_guard import enforce_on_insert

    await enforce_on_insert(org=org, namespace=namespace, value=value, policy=policy)
    return policy


async def _embed_and_check(
    input: Any,
    existing: MemoryRow,
    embedder: Any,
    serialized_value: str,
    cfg_task: Any,
    *,
    op: str,
    probe: bool,
    tags: list[str],
    attested: bool,
    held: bool,
) -> tuple[list[float], list[float], str, Any, list[float]]:
    """(the revised value's vector, its key's vector, the key text embedded, the conflict
    verdict, the replaced value's vector) for a searchable row; empty ones and None for a
    row with no `embedder`. An undecided revision (by its new `tags`, and `attested`: a
    person's attestation binds its new text) disputes nothing: its conflict lands clear,
    owing no judgement, and it probes no restatement; so does a distilled event's, and that
    of a revision past its end.
    `probe`: the replaced value of a decided revision, when live and searchable, is
    embedded in the same request, for the restate probe (`restates`). `held`: the revision
    keeps the text of a row a person stands behind (`protection.undemoted`)."""
    if embedder is None:
        return [], [], "", None, []
    # Same embed text as memory.set (topic-keying aside). Recompute the
    # key embedding too (its vector lives only on the embeddings table)
    # and mirror the prior ranking signals forward, else FINAL surfaces
    # zeroed columns. Humanized key form must match memory.set's input or
    # the same key embeds two different ways.
    key_text = key_axis_text(existing.memory_key or "")
    stage = memory_stage.stage_of(
        existing.memory_type, tags, person_attested=attested, pinned=existing.pinned
    )
    # A revision keeps the row's `valid_to`, and one of an expired row clears the expiry
    # (`_refuse_blind_revival`).
    ended = past_end(None, existing.valid_to)
    embed_retired = (
        probe
        and stage != "undecided"
        and not memory_stage.is_distilled_event(existing.source_trace)
        and existing.status in SERVED_STATUSES
    )
    # The revision stays where its row is stored, under the row's label removals.
    embedding, key_embedding, retired_vec = await _embed_value_and_key(
        embedder,
        _build_embed_text(
            serialized_value,
            memory_key=existing.memory_key,
            applies_when=getattr(existing, "applies_when", None),
        ),
        key_text,
        restates.retired_text(existing, serialized_value) if embed_retired else "",
        stored=Stored(existing.org, existing.namespace, existing.reach_removed),
    )
    conflict_result = await row_verdict(
        existing,
        serialized_value=serialized_value,
        tags=_revised_tags(input, existing),
        embedding=embedding,
        cfg_task=cfg_task,
        op=op,
        undecided=stage == "undecided",
        ended=ended,
    )
    conflict_result = memory_stage.undisputed(
        conflict_result,
        existing.memory_type,
        tags,
        pinned=existing.pinned,
        person_attested=attested,
        source_trace=existing.source_trace or "",
    )
    if held:
        conflict_result = protection.undemoted(conflict_result, existing)
    return embedding, key_embedding, key_text, conflict_result, retired_vec


class _Standing(NamedTuple):
    """Who stands behind a revision's text."""

    # What a new text changes: the attestation a person's own edit writes over a text a person
    # verified, and who made the pin the row keeps, which is no longer the person who pinned a
    # row that expired (`provenance.carried_pin`).
    columns: dict[str, Any]
    # A person attested the text, by that edit or by the row's attestation, which the version
    # carries and which still binds a value it keeps.
    attested: bool
    # An agent keeps the text of a row a person stands behind (`protection_gate.holds`).
    held: bool


async def _standing_behind(existing: MemoryRow, new_sha: str, *, pipeline: bool) -> _Standing:
    """Who stands behind the text of the hash `new_sha` once it is written over `existing`."""
    columns = {} if pipeline else app_provenance.vouched(existing, new_sha, at=written_now())
    attested = bool(columns) or memory_stage.person_attested(
        existing.verified_by, existing.verified_sha256, new_sha
    )
    if existing.pinned and new_sha != existing.content_sha256:
        columns["pinned_by"] = await app_provenance.carried_pin(existing)
    held = new_sha == row_content_sha256(existing) and protection_gate.holds(existing)
    return _Standing(columns, attested, held)


async def _revision_label(
    input: Any, existing: MemoryRow, shared: share.Share | None
) -> tuple[LabelSet | None, Mapping[str, Any], bool | None]:
    """The label a revision of `existing` stores in place of the head's, its columns in the
    row, and whether every item it carries admits the caller, as the request's settlement
    of them found, for the pin guard (`pin_guard.refuse_beside_pin`'s `items_read`). A
    share's: `share.Share.label`, `columns` and `items_read`; a share of a row shared
    already keeps the row's label and passes the settlement of its items. A caller's: the
    writer's (`_label`) joined with the head's (`write.revised_label`, which refuses one the
    row cannot carry where it is, a kind row by the revision's tags too), settled by the
    writer's check (`pin_guard.written_label`). No label for a revision that keeps the
    head's: one that computed none, or whose writer's label adds nothing to the head's. Its
    set is stored right before the row, once every refusal of `_write_revision` has passed
    (`_land_revision`), so a revision refused before then stores none; a head moved since
    the read (503 `ADMISSION_CONTENDED`) leaves the set stored, serving no row."""
    if shared is not None:
        if shared.columns is None:
            return None, {}, shared.items_read
        return shared.label, shared.columns, shared.items_read
    if input._label is None:
        return None, {}, None
    tags = _revised_tags(input, existing)
    stored = await revised_label(input.org, input._label, existing, tags=tags)
    if stored is None:
        return None, {}, None
    return stored, labels.label_columns(stored), pin_guard.written_label(stored).items_read


async def _write_revision(
    input: Any,
    existing: MemoryRow,
    ch: Any,
    *,
    op: str,
    pipeline: bool = False,
    files: Sequence[str] | None = None,
    owed_ok: bool = False,
    shared: share.Share | None = None,
) -> MemoryUpdateByIdOutput:
    """The write half shared by memory.update_by_id and memory.update: lock, expiry/revive, hash
    precondition, char cap, blacklist, one new version row, its audit row, embedding refresh,
    then same-key supersession and the restate probe of the value it replaced.
    `input` carries value / tags / concepts / entities / if_match_sha256 / char_limit / revive
    (and, for memory.update, confidence). `pipeline`: the revision is one nobody asked for
    (`revise_as_pipeline`), which may give the row's `files`; a caller's keeps them. With
    `owed_ok`, its `clear` revision that owes the resolver a judgement keeps the owed mark.
    `shared`: a share's (`share.prepare`). The row stores the label `_revision_label`
    gives, a share's or a caller's joined with the head's, and a new text meets the pinned
    rows of that label's set, judged by whether every item of it admits the caller as the
    request's settlement found (a share's, or the writer's check of its reads)."""
    import server.memory.store as memory_repo

    _refuse_unrevisable(input, existing, op=op)
    stored, relabel, items_read = await _revision_label(input, existing, shared)

    # Above the head it revises: one written on a replica whose clock is ahead included.
    new_version = version_over(existing)
    new_confidence = getattr(input, "confidence", None)
    new_value, serialized_value, new_sha, new_tags, new_concepts = _revised_fields(input, existing)
    enforce_char_limit(input.char_limit, serialized_value)

    # Refuse a blacklisted value as memory.set does, so an edit cannot smuggle one in.
    policy = await refuse_blacklisted(input.org, existing.namespace, serialized_value)
    behind = await _standing_behind(existing, new_sha, pipeline=pipeline)
    revised_columns = {**behind.columns, **relabel}
    pin_asked = await pin_guard.refuse_new_text(
        existing, new_value, new_sha, new_tags, revised_columns, ch=ch, items_read=items_read
    )

    # The new value meets memory.set's conflict check BEFORE the version is written, so a pinned
    # contradiction never lands; a non-searchable type meets none. It is labelled as memory.set
    # labels one: a value that now holds a high shape is 'high' and is not embedded.
    sensitivity, new_tags = await update_sensitivity(
        existing, serialized_value, new_tags, held=behind.held
    )
    # The list the revision declares, or the row's entities its new value still names.
    declared = input.entities is not None
    entities = _revision_entities(
        input.entities, existing, new_value, new_sha, sensitivity == "high"
    )
    searchable = is_embedded(existing.memory_type, sensitivity)
    embedder = get_embedder() if searchable else None
    if embedder is not None:
        # Before the version row lands beside an embedding the coded table refuses.
        await codes_state.refuse_width("memory_embeddings", embedder.dim)
    # The namespace's write config in one round trip beside the embedding call, as memory.set's.
    cfg_task = _cf_start_write_config(input.org, existing, embedder is not None)
    embedding, key_embedding, key_text, conflict_result, retired_vec = await _embed_and_check(
        input,
        existing,
        embedder,
        serialized_value,
        cfg_task,
        op=op,
        probe=not pipeline,
        tags=new_tags,
        attested=behind.attested,
        held=behind.held,
    )
    duplicate_of_id, status_cols = status_columns(conflict_result)
    # memory_id is preserved (carried from `existing`) — usage events and
    # peers' conflict_with arrays key on it, so rotating it would dangle them.
    memory_row = memory_repo.build_memory_version_row(
        existing,
        value=serialized_value,
        value_json=json_column(new_value, serialized_value),
        version=new_version,
        updated_at=memory_repo.written_now(),
        run_id=_revision_run_id(input, existing),
        **await _writer_columns(existing, pipeline, getattr(input, "evidence_class", None)),
        **_revised_trace(existing, new_value),
        **_saved_support(input, existing, pipeline),
        tombstoned_at=None,
        char_limit=input.char_limit,
        content_sha256=new_sha,
        **(
            memory_repo.capture_columns(app_provenance.capture_origin(), new_sha)
            if existing.content_sha256 != new_sha
            else {}
        ),
        tags=new_tags,
        concepts=new_concepts,
        sensitivity=sensitivity,
        **({} if entities is None else {"entities": stored_entities(entities, declared=declared)}),
        **({"expires_at": None} if input.revive else {}),
        **({} if files is None else {"files": list(files)}),
        **({"confidence": float(new_confidence)} if new_confidence is not None else {}),
        **_said_of_old_value(input),
        **status_cols,
        **revised_columns,
    )
    if not pin_asked:
        await pin_guard.refuse_beside_pin(memory_row, ch=ch, head=existing, items_read=items_read)
    unserved = () if pipeline else await unserved_over(existing, memory_row)
    mark = await same_key_mark(
        conflict_result,
        org=input.org,
        namespace=existing.namespace,
        memory_row=memory_row,
        policy=(await cfg_task).policy,
    )
    if pipeline:
        _refuse_unsettled(conflict_result, mark, owed_ok=owed_ok)
    # If searchable, prepare the embedding row too. The authority commits the
    # memory row before publishing its embedding, as memory.set does.
    emb_rows = (
        [
            _update_embedding_row(
                existing,
                memory_row,
                embedder,
                embedding,
                key_embedding,
                has_key=bool(key_text),
                conflict_checked_at=mark,
            )
        ]
        if embedder is not None
        else []
    )
    with admission.unserved(unserved):
        pending = await _land_revision(
            existing,
            memory_row,
            emb_rows,
            policy,
            ch,
            searchable=searchable,
            high=sensitivity == "high",
            record=functools.partial(
                _record_revision,
                memory_row,
                op=op,
                conflict_result=conflict_result,
                duplicate_of_id=duplicate_of_id,
                label=input._label,
            ),
            op=op,
            own=not pipeline,
            label=stored,
        )
    follows: list[Follow] = []

    def follow() -> None:
        # After the revision's own relations, so the follow sees the successor they state.
        follow_beside_response(
            org=input.org,
            namespace=existing.namespace,
            pairs=follows,
            op=op,
            agent=str(existing.agent),
            user_id=str(existing.user_id),
        )

    try:
        # Its version was drawn when the write began: a slow write indexes its own BM25 stats
        if not pg.enabled():  # under Postgres the lane that sends it does
            after_write.index_late_rows(emb_rows, ch=ch)
        conflict_result = await land_verdict(existing, conflict_result, ch, follows)
        await _supersede_and_probe(
            existing,
            memory_row,
            ch,
            await cfg_task,
            follows,
            person_attested=behind.attested,
            pipeline=pipeline,
            retired_vec=retired_vec,
            landed=conflict_result,
            op=op,
        )
        await _revised_edges(
            existing, memory_row, new_value, new_sha, sensitivity, entities, declared, op=op, ch=ch
        )
        await _state_revision_facts(input, existing, memory_row, new_value, op=op, ch=ch)
    except Exception as e:
        if pending is not None:  # committed: what it retired is followed, and the 503 stands
            follow()
            raise pending from e
        raise
    follow()
    if pending is not None:
        raise pending
    return _revision_answer(memory_row, new_version, new_sha, conflict_result, duplicate_of_id)


async def _state_revision_facts(
    input: MemoryUpdateInput | MemoryUpdateByIdInput,
    existing: MemoryRow,
    memory_row: dict[str, Any],
    new_value: Any,
    *,
    op: str,
    ch: Any,
) -> None:
    """The relations and entity types a revision of `existing` states on its new row. One
    that sends no types and changes the value keeps the types of the entities the new
    value still names."""
    previous = row_content_sha256(existing)
    kept = input.entity_types is None and memory_row["content_sha256"] != previous
    await asyncio.gather(
        project_stated_relations(
            memory_row, new_value, input.relations, revised=True, op=op, ch=ch
        ),
        project_stated_types(
            memory_row,
            input._types,
            input.relations,
            sent=input.entity_types or (),
            revised=True,
            also_named=existing.entities,
            keep_from=previous if kept else None,
            op=op,
            ch=ch,
        ),
    )


def _revision_answer(
    memory_row: dict[str, Any],
    new_version: int,
    new_sha: str,
    conflict_result: Any,
    duplicate_of_id: str,
) -> MemoryUpdateByIdOutput:
    """The answer of a revision that wrote `memory_row`; its ontology notes are answered
    when the row states its relations (`graph_holders.states_graph_facts`)."""
    out = MemoryUpdateByIdOutput(
        updated=True,
        new_version=new_version,
        content_sha256=new_sha,
        conflict_verdict=conflict_result.verdict if conflict_result is not None else "",
        conflict_peers=len(conflict_result.peers) if conflict_result is not None else 0,
        duplicate_of=duplicate_of_id,
    )
    out._states_facts = graph_holders.states_graph_facts(memory_row)
    return out
