"""Memory plane handlers — long-tail RMT path against `loom.memory`.

memory.set additionally writes to `loom.memory_embeddings` when the type
is searchable (semantic, procedural, preference). Episodic memory is
session-scoped and not embedded.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

from fastapi import HTTPException

from server.auth import machines
from server.auth.context import caller_in, current_auth
from server.auth.fail_closed import private_answer
from server.code.app.member_writes import assert_own_row
from server.core import (
    audit_label,
    governance_journal,
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
    tenant_slots,
)
from server.core.background import gather_or_cancel, register_deferred_task, retrieve_task
from server.core.ch import (
    BestEffortClaim,
    BestEffortSlots,
    BusyError,
    best_effort,
    best_effort_limit,
    get_client,
    query_step_tag,
)
from server.core.datetimes import as_aware_utc, naive_utc_now, parse_iso_dt
from server.core.diagnostics import log_apart
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    LoomServerError,
    OrgMovingError,
    PastTimeUnsupportedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256, sha256_value_json
from server.core.naming import SENTINEL, named
from server.core.past_time import Instants
from server.core.per_item_scope import OwnKept
from server.core.read_envelope import Coverage
from server.embedding import get_embedder
from server.identity.app.per_item_facts import caller_own_kept
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, narrower
from server.memory.api.models_crud import (
    MemoryClearInput,
    MemoryClearOutput,
    MemoryDeleteInput,
    MemoryDeleteOutput,
    MemoryDeleteVersionInput,
    MemoryDeleteVersionOutput,
    MemoryGetByIdInput,
    MemoryGetByIdOutput,
    MemoryGetInput,
    MemoryGetOutput,
    MemorySetInput,
    MemorySetOutput,
    MemoryTouchInput,
    MemoryTouchOutput,
    MemoryTouchResult,
    MemoryUnpinInput,
    MemoryUnpinOutput,
    _RecallByAgent,
)
from server.memory.api.models_instructions import InstructionRef
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_labels import disclosure_sent
from server.memory.app import (
    decision_mirror,
    graph_write_marks,
    labels,
    names_replaced,
    past_time,
    per_item_marks,
    pg_admission,
    private_notes,
    searched,
    webhooks,
)
from server.memory.app.code_state import (
    CodeStateOut,
    read_states,
    set_dependencies,
    set_states,
    wants_dependencies,
    wants_states,
)
from server.memory.app.decision_trust import (
    RowTrust,
    apply_row_trust,
    keep_item_words,
    row_trust,
    without_words,
)
from server.memory.app.expiry import FailedMirrors
from server.memory.app.extract.line_isolation import in_line_rows
from server.memory.app.get_output import (
    duplicate_of_shown,
    item_fields,
    past_output,
    reads_usage_totals,
    row_output,
    verdict_from_status,
)
from server.memory.app.protected_marks import mark_protected
from server.memory.app.provenance import writer_actor
from server.memory.app.read_coverage import id_read_coverage, present_read_coverage
from server.memory.app.upstream import RowUpstream, upstream_changes
from server.memory.app.write import handle_memory_set
from server.memory.domain import fact_scope, protection
from server.memory.domain import lock as _lock
from server.memory.domain import trust as _trust
from server.memory.domain.delete_marks import (
    CORRECTION_TRACE,
    DELETED_LABEL_TRACE,
    Removed,
    delete_version_trace,
    trace_body,
)
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.event_refs import EventRef
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.labels import Pair
from server.memory.domain.past_time import Verdict
from server.memory.domain.provenance import chunk_class, fenced_class
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.resolved_head import assert_head_at
from server.memory.domain.review_policy import holds_fact
from server.memory.domain.search_types import NotesRead, split_chunk_key
from server.memory.domain.served import served_totals
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.domain.webhook_events import memory_change
from server.memory.store import key_write_lock, pg_delete_checks, protection_gate, written_value
from server.memory.store.code_links import StoredAt
from server.memory.store.delete_checks import (
    WITHDRAWAL_MIGRATION,
    checked_state_sha256,
    refuses,
)
from server.memory.store.embeddings import vector_models
from server.memory.store.inserts import insert_memory_versions
from server.memory.store.lifecycle import hear_new_rows
from server.memory.store.lookups import with_parent_classes, without_chunks_under_high
from server.memory.store.pg_memory import AdmissionContendedError, SourceDeletedError, unchanged
from server.memory.store.rows import (
    Identity,
    IdentityKey,
    MemoryRow,
    key_in_namespace,
    next_version,
    row_field,
    version_over,
)
from server.memory.store.shared import fetch_shared
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

MEMORY_PIN = "memory.pin"
# The versions memory.delete removes with a person's kept version: none, as it goes alone
# (`Pair.others`), so none is read for it.
_ALONE: Final[Pair[Any]] = Pair(served=None, hidden=(), live=())


# Leaf module (no internal imports) shared with memory.app.retrieval to
# avoid a circular import.
from server.memory.domain.memory_types import (  # noqa: E402
    KIND_TYPES,
    is_embedded,
    is_searchable_type,
)
from server.memory.domain.sensitivity import reads_high, value_reads_high  # noqa: E402


def existing_context_limit(msgs: list[dict[str, str]], limit: int) -> int:
    """How many existing memories an extraction sees. A short transcript (the compact-prompt
    tier) states one or two facts, often an update of one already stored, and an update's
    target ranks 1st or 2nd of the namespace's facts, so it gets
    `memory_extract_existing_short_limit` rows (`limit` when that is 0). A long transcript
    gets none: shown the namespace's facts, the extractor links a later session's details to
    them instead of writing them. The write path's checks catch the exact and near-exact
    repeats, and `loom.verify_durable` drops a coding capture's restatements of a stored
    memory."""

    short = int(settings.memory_extract_existing_short_limit)
    tier = int(settings.memory_extract_compact_prompt_max_chars)
    chars = sum(len(str(m.get("content", ""))) for m in msgs)
    if tier <= 0 or chars > tier:
        return 0
    return min(limit, short) if short > 0 else limit


async def _fetch_relevant_existing_memories(
    identity: Any,  # memory_repo.Identity
    msgs: list[dict[str, str]],
    *,
    limit: int = 50,
    line: ServeLine | None = None,
    write_tags: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """Retrieve the `limit` existing memories under `identity` most
    semantically relevant to `msgs`, as extractor cross-session dedup
    context (recency alone loses early sessions in long haystacks). With
    `line`, only the rows that line is served: a session or branch row of
    another line is no context for this capture. With `write_tags`, the tags its facts are
    written with, nor is a row one of their repositories is not served
    (`fact_scope.covers_repositories`): a fact left out as already known would be served in
    no session there.

    Returns `{memory_key, value, content_sha256, scope}` dicts, `scope` the
    row's `fact_scope.scope_id`. Fail-open: caller wraps in try/except; we
    never block extraction.
    """
    query_text = (
        " ".join(str(m.get("content", "")).strip() for m in msgs if m.get("role") == "user")[:1024]
        or " ".join(str(m.get("content", "")).strip() for m in msgs)[:1024]
    )
    if not query_text:
        return []

    top_k = existing_context_limit(msgs, limit)
    if top_k <= 0:
        return []
    repos = [t for t in write_tags or () if t.startswith(fact_scope.REPO_PREFIX)]
    if write_tags is not None and not repos:
        # The bare prefix names no repository: the search keeps only rows with no `repo:`
        # tag, all that a capture with none is shown.
        repos = [fact_scope.REPO_PREFIX]
    nearest = await nearest_existing_rows(identity, query_text, top_k, repo_tags=repos)
    return [
        {
            "memory_key": r.memory_key,
            "value": str(r.value)[:200] if r.value is not None else "",
            # sha over canonical JSON so the caller can hash-dedup extractions.
            "content_sha256": served_content_sha256(r.value),
            "scope": fact_scope.scope_id(r.tags, r.session_id),
        }
        for r in in_line_rows(nearest, line)
        if write_tags is None or fact_scope.covers_repositories(r.tags, write_tags)
    ]


async def nearest_existing_rows(
    identity: Any,  # memory_repo.Identity
    query_text: str,
    top_k: int,
    *,
    query_vec: list[float] | None = None,
    tags: list[str] | None = None,
    repo_tags: Collection[str] = (),
) -> list[Any]:
    """The rows read back for the fact hits of `identity`'s agent and user, in any
    session, nearest `query_text` (`query_vec` when the caller has its vector), nearest
    first: each hit's key as the row a read of it in any session serves, a live row before
    a retired one. With `tags`, only hits and rows that carry one of them; with `repo_tags`,
    no hit tagged only with other repositories takes a place. Never a row that is or reads
    'high': the callers show these rows to an LLM provider."""
    import server.memory.store as memory_repo
    from server.memory.app import retrieval as memory_search

    embedder = get_embedder()
    if query_vec is None:
        query_vec = await embedder.embed(query_text)
    search_query = memory_search.SearchQuery(
        org=identity.org,
        namespace=identity.namespace,
        scope="private",
        agent=identity.agent,
        embedding_model=embedder.model_name,
        query_vec=query_vec,
        top_k=top_k,
        user_id=identity.user_id,
        query_text=query_text,
        search_mode="semantic",
        tags=tags or [],
        repo_tags=tuple(repo_tags),
        # Only a fact row can be updated or restated. Chunk hits would take about half of
        # the slots and resolve to nothing, and the chunk leg would be a second query on
        # every extraction.
        execution_planes=["fact"],
        chunk_max_share=0.0,
    )
    # Not on the request's vector-scan slot, as a write's conflict check is not: a refusal
    # here would store a duplicate or miss a forget.
    with tenant_slots.uncounted():
        hits = await memory_search.vector_search(search_query)
    if not hits:
        return []

    # Resolve the exact vector hits by key (not via memory.list, which caps
    # and would drop old-but-relevant memories in long-lived namespaces).
    hit_keys: list[str] = []
    seen: set[str] = set()
    for h in hits:
        if h.memory_key not in seen:
            seen.add(h.memory_key)
            hit_keys.append(h.memory_key)
    # The hits come from every session of this identity; resolve them across sessions too.
    # Keyed to the session being written, the lookup would return nothing for any row an
    # earlier session wrote, and most extraction calls are the first call of their session.
    any_session = memory_repo.Identity(
        org=identity.org,
        namespace=identity.namespace,
        agent=identity.agent,
        user_id=identity.user_id,
        session_id="*",
    )
    # A 'high' row never goes into a prompt, which is sent to the LLM provider; the read
    # leaves them out before it picks one per key, so another session's 'high' row hides
    # no plain one.
    rows = await memory_repo.get_many_by_keys(
        any_session, hit_keys, scope=request_scope(), exclude_high_sensitivity=True
    )
    by_key = {r.memory_key: r for r in rows}
    found = [by_key.get(h.memory_key) for h in hits]
    # The read takes the row of a key it serves in any session, which may carry none of
    # `tags` where the hit did. A row whose value reads as high, whatever its label, is not
    # shown to the model.
    return [
        r
        for r in found
        if r is not None and (not tags or set(tags) & set(r.tags)) and not value_reads_high(r.value)
    ]


def chunk_parent_key(memory_key: str) -> str:
    """The parent memory key a memory.set chunk id names, "" for anything else. memory.set
    writes a key's chunks under the session id `memory.set:<memory_key>`, so the parent is
    readable from the id alone."""
    session_id, idx = split_chunk_key(memory_key)
    if idx is None or not session_id.startswith("memory.set:"):
        return ""
    return session_id[len("memory.set:") :]


async def _get_chunk_with_neighbors(input: MemoryGetInput) -> MemoryGetOutput:
    """Resolve a `chunk:{session_id}:{chunk_index}` key from
    loom.memory_chunks, plus chunk_index ±1 neighbors, stitched into the
    `value` field so callers get a coherent passage. The passage names the class of
    the strictest of its chunks (`provenance.chunk_class`), from their traces and their
    parents' classes (`with_parent_classes`). A chunk of a long value whose writer holds a
    live `high` head of the key is not read (`without_chunks_under_high`): its id answers
    as a missing chunk's does, and it is in no passage as a neighbour."""
    # `chunk:<session_id>:<chunk_index>` — the session id may itself carry colons
    # (`memory.set:<memory_key>`), so the index is the last field, not the third.
    session_id, idx = split_chunk_key(input.memory_key)
    if not session_id or idx is None:
        return MemoryGetOutput(found=False)

    # The read's user bound — the body's user, or the one a token is pinned to
    # (read_user_id; a body naming another user is refused, as memory.search
    # refuses it) — keeps the chunk and its neighbours to that user's rows;
    # chunks stamped '-' (no user) are not served under a bound.
    from server.identity.domain.read_scope import resolve_read_filters

    bound = resolve_read_filters(
        requested="namespace", user_id=input.user_id, session_id=None, auth=current_auth()
    ).user_id
    params: dict[str, Any] = {
        "org": input.org,
        "sid": session_id,
        "lo": max(0, idx - 1),
        "hi": idx + 1,
    }
    # A chunk carries its memory row's label columns: one the request may not read is
    # absent, as its row is.
    in_label = await label_scope.where(
        params, org=input.org, targets=[input.namespace], table="loom.memory_chunks"
    )
    user_pred = ""
    if bound is not None:
        user_pred = "AND user_id = {uid:String}"
        params["uid"] = bound
    ch = get_client()
    rows = await ch.query_all(
        f"""
        SELECT chunk_index, content, parent_memory_key, embedding_dim, source_url,
               namespace, label_set_id, reach_removed, agent, user_id
        FROM loom.memory_chunks FINAL
        WHERE org = {{org:String}}
          AND {in_label}
          AND session_id = {{sid:String}}
          AND chunk_index BETWEEN {{lo:UInt32}} AND {{hi:UInt32}}
          {user_pred}
          AND tombstoned_at IS NULL
        ORDER BY chunk_index ASC
        """,
        params=params,
    )
    # A `high` write retires its key's chunks: one still live is not served by its key, and
    # a request for it answers as for a chunk that is not there, with no audit row.
    rows = await without_chunks_under_high(
        rows, org=input.org, namespace=input.namespace, session_id=session_id, ch=ch
    )
    target = next((r for r in rows if int(r["chunk_index"]) == idx), None)
    if target is None:
        return MemoryGetOutput(found=False)

    # A chunk that reads as high, or that was written without a vector for holding part
    # of a high shape, is served only when its own key is read, and that read is audited
    # as a key read of a 'high' row is. A neighbour is context the caller did not name: a
    # held one is left out of the passage.
    def held(row: dict[str, Any]) -> bool:
        return int(row["embedding_dim"]) == 0 or reads_high(str(row["content"]))

    if held(target):
        from server.observability import audit as _audit

        note_budget_shape("audited")
        await _audit.emit(
            "memory.sensitive_read",
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor(input.agent),
            subject={
                "memory_key": input.memory_key,
                "session_id": session_id,
                "chunk_index": idx,
                **audit_label.subject_field(target),
            },
        )
    rows = [r for r in rows if r is target or not held(r)]
    stitched = "\n\n".join(str(r["content"]) for r in rows)
    # The passage is built from several chunks: it takes the strictest of their classes,
    # each read with its parent key's rows under any agent, session and run of the
    # namespace, inside the read's user bound: a row of another user classes no chunk.
    copied = chunk_class(
        *await with_parent_classes(
            rows,
            org=input.org,
            namespace=input.namespace,
            agent="*",
            user_id=bound,
            session_id=None,
            session_ids=[],
            run_id=None,
            ch=ch,
        )
    )

    return MemoryGetOutput(
        found=True,
        memory_type="episodic",
        value={
            "session_id": session_id,
            "chunk_index": idx,
            "parent_memory_key": str(target.get("parent_memory_key") or ""),
            "content": stitched,
            "neighbor_count": len(rows) - 1,
        },
        confidence=1.0,
        version=0,
        pinned=False,
        tags=[],
        entities=[],
        source_class=copied,
    )


def same_user(row: Any, identity: Any) -> bool:
    """Whether a row an any-agent (`agent="*"`) lookup returned belongs to the caller's
    user. That lookup keeps a named user but opens the axis for the unset user '-', which
    only the scope it is given (`user_scope`) narrows: the check keeps `user_id`'s
    partition (tests/integration/test_memory_get.py::test_per_user_isolation) under any
    scope. After a read under `user_scope` it cannot fail; it stays as the fail-closed
    backstop for a lookup whose scope is widened. The agent does not partition memory."""
    return str(getattr(row, "user_id", "") or "") == str(getattr(identity, "user_id", "") or "")


def user_scope(user_id: str) -> ReadFilters | None:
    """The request's read scope narrowed to `user_id`'s rows: a lookup under the `*` agent
    then reads the newest row of that user, not of the namespace, so another user's newer
    row of a key never hides the caller's own. None, which a caller answers as a miss, when
    the request's scope is already narrowed to another user: narrowing never widens it."""
    requested = request_scope()
    if requested.narrowed and requested.user_id != user_id:
        return None
    return ReadFilters(
        scope=narrower(requested.scope, "own_user"),
        user_id=user_id,
        session_id=requested.session_id,
    )


async def _held_by_another_user(identity: Any, memory_key: str, *, strong: bool = False) -> str:
    """The user_id a live, unexpired row of `memory_key` is held under, for a caller that
    named no user and holds no live row of the key; '' when it named one or no such row lies
    inside its read scope. The read keeps the request's scope and, under the `*` agent, the
    caller's session, so it names no row the caller could not read by naming that user.
    The hint is read from the row, so the run's record takes the row's label columns as a
    served row's (`request_work.note_served_row`).
    `strong`: read as the miss it explains did, so a replica's older version is not named."""
    import server.memory.store as memory_repo
    from server.memory.app.read_receipts import row_label
    from server.observability.otel import traced

    if identity.user_id != SENTINEL:
        return ""
    # A concrete agent's miss falls back to any session; a `*` agent's read kept its own.
    session = identity.session_id if identity.agent == "*" else "*"
    wide = identity.model_copy(update={"agent": "*", "session_id": session})
    with traced("ch.query.memory", op="held_by_another_user", memory_key=memory_key):
        row = await memory_repo.get_by_key(
            wide,
            memory_key,
            fresh=True,
            strong=strong,
            include_expired=False,
            scope=request_scope(),
        )
    held = str(getattr(row, "user_id", "") or "") if row is not None else ""
    if row is None or not held or held == identity.user_id:
        return ""
    request_work.note_served_row(str(row.namespace), **row_label(row))
    return held


def _held_elsewhere(user_id: str, session: str | None = None) -> str:
    """The hint for a no-user miss; `session`: the one session the hint read, when any."""
    where, there = (f" in session_id {session!r}", " there") if session else ("", "")
    return (
        f"No live, unexpired row of this key without a user_id{where}; it is live{there} "
        f"under user_id {user_id!r}."
    )


async def _get_miss(identity: Any, memory_key: str) -> MemoryGetOutput:
    """memory.get's answer for a key the caller's user holds no live, unexpired row of. A
    get under the `*` agent that named no user already read the key across users, and one
    that named a user is told of no other (`_held_by_another_user`), so nothing is asked
    again."""
    held = "" if identity.agent == "*" else await _held_by_another_user(identity, memory_key)
    why = f"{_held_elsewhere(held)} Send that user_id to read it." if held else ""
    return MemoryGetOutput(found=False, next=why)


def _nothing_deleted(
    user_id: str, held: str = "", session: str | None = None
) -> MemoryDeleteOutput:
    """memory.delete's answer when it deleted nothing: no live row of the key for `user_id`,
    or, for a call that named no user, the user_id `held` the key is live under. `session`:
    the one session a delete under the `*` agent read, when it named one."""
    whose = "without a user_id" if user_id == SENTINEL else f"for user_id {user_id!r}"
    where = f"in session_id {session!r}" if session else "or session"
    why = (
        _held_elsewhere(held, session)
        if held
        else f"No live row of this key {whose}, under any agent {where} "
        "(deleted already, or never written)."
    )
    return MemoryDeleteOutput(
        tombstoned=False, found=False, version=next_version(), next=f"Nothing deleted. {why}"
    )


async def _point_lookup(
    identity: Any,
    input: MemoryGetInput,
    *,
    wide: bool = True,
    fallback_at_once: bool = False,
    own_kept: OwnKept | None = None,
) -> MemoryRow | None:
    """The row at `input.memory_key` for this identity, else, when `wide`, the same
    user's row under any agent and session, with its usage counters as stored: memory.get
    raises them to the totals (`counted_row`).

    A get names a key, not the agent that wrote it: a Claude Code session (agent
    `claude-code`) asking for a key loom_search just served must find the row even when the
    MCP default agent wrote it. The caller's own row wins over a namesake; the `*` form is
    the fallback, filtered to the caller's user, and it answers a live row before another
    agent's retired one (`reads.WILDCARD_KEY_ORDER`). With `fallback_at_once` (the memory.get
    op), on ClickHouse, the fallback is read at once with the own row when its lane
    (`_fallback_slots`) and the pool each have a slot free, and the lookup stops waiting for
    it once the own row answers; otherwise it is read after a miss.

    `own_kept` (an automatic read's, or an earlier store read's, `PerItemScope.own_kept`;
    `per_item_scope._reads_back_own_saves`): when neither read finds a row of the user the
    get names, the caller's own row of the key under the same agent and session that a
    write kept for its person, filed under the person's user (`_own_kept_row`). Under the
    wildcard agent the one read takes it after every row of that user."""
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    strong = bool(getattr(input, "_strong_read", False))  # procedure RMW: latest version

    async def read(
        who: Any, filters: ReadFilters, op: str, own_kept: OwnKept | None = None
    ) -> MemoryRow | None:
        with traced("ch.query.memory", op=op, memory_key=input.memory_key):
            return await memory_repo.get_by_key(
                who,
                input.memory_key,
                # moot here: the caller's own_write_reads makes it one sequential read
                fresh=True,
                strong=strong,
                include_expired=False,  # an expired fact reads as gone, like search
                scope=filters,
                own_kept=own_kept,
            )

    scope = user_scope(identity.user_id) if wide and identity.agent != "*" else None
    if scope is None:
        return await read(identity, request_scope(), "point_lookup", own_kept)
    namespace_wide = memory_repo.Identity(
        org=identity.org,
        namespace=identity.namespace,
        agent="*",
        user_id=identity.user_id,
        session_id="*",
    )
    read_any_agent = functools.partial(read, namespace_wide, scope, "point_lookup_wide")
    any_agent_task = None
    if fallback_at_once and not pg.enabled():
        # Built outside the lane and kept for the request (`namespace_labels.scope_memo`),
        # so the lookup reuses it and is the lane's only statement.
        await label_scope.scope(identity.org, [identity.namespace])
        claim = BestEffortClaim(_fallback_slots(), width=asyncio.Semaphore(1))
        # Not `create_deferred_task`: on a miss this is the get's own read, so it keeps the
        # request's ClickHouse blocks. Not cancelled after a hit: that closes its pooled
        # connection.
        with best_effort(claim), query_step_tag("any_agent_at_once"):
            any_agent_task = asyncio.create_task(
                read_any_agent(), name="memory.get any-agent lookup"
            )
        register_deferred_task(any_agent_task)
        any_agent_task.add_done_callback(retrieve_task)
    try:
        own = await read(identity, request_scope(), "point_lookup")
    except asyncio.CancelledError:
        if any_agent_task is not None:
            any_agent_task.cancel()  # the get was cut
        raise
    if own is not None:
        return own
    if any_agent_task is None:
        found = await read_any_agent()
    else:
        try:
            found = await any_agent_task
        except BusyError:  # no slot was free at once: read it in turn
            found = await read_any_agent()
    if found is not None and same_user(found, identity):
        return found
    if own_kept is None:
        return None
    return await _own_kept_row(
        identity, input.memory_key, own_kept, strong=strong, include_expired=False
    )


@functools.cache
def _fallback_slots() -> BestEffortSlots:
    """The lane of memory.get's at-once any-agent lookups (`ch.best_effort_limit`)."""
    return BestEffortSlots(limit=best_effort_limit())


def _within_read_scope(input: MemoryGetInput) -> MemoryGetInput:
    """Exact-key reads are still reads: the token's read-scope ceiling applies before the
    point-lookup identity is built, so a token pinned to one end user cannot name another
    user in the body and read that row by key."""
    from server.identity.domain.read_scope import resolve_read_filters

    filters = resolve_read_filters(
        requested="namespace",
        user_id=input.user_id,
        session_id=input.session_id,
        auth=current_auth(),
    )
    identity_updates: dict[str, str] = {}
    if filters.user_id is not None and filters.user_id != input.user_id:
        identity_updates["user_id"] = filters.user_id
    if filters.session_id is not None and filters.session_id != input.session_id:
        identity_updates["session_id"] = filters.session_id
    return input.model_copy(update=identity_updates) if identity_updates else input


class ReadableRow(NamedTuple):
    """A row `readable_version` found: its version, its served content hash, the identity
    tuple it is stored under, its status, whether it awaits review, its provenance
    pointer as `memory.get` serves it (`delete_marks.trace_body`) and, for a row an
    accepted correction plan published, the hash its write took of its value, never its
    value."""

    version: int
    content_sha256: str
    agent: str
    user_id: str
    session_id: str
    status: str
    requires_review: bool
    source_trace: str
    # '' for a row no plan published and for one read without its text.
    written_sha256: str = ""


def _readable(row: MemoryRow) -> ReadableRow:
    """`row`, a row a point read found, as a `ReadableRow`."""
    trace = trace_body(row.source_trace)
    written = ""
    if row.value_text and trace.startswith(CORRECTION_TRACE):
        written = sha256_value_json(row.value_text)
    return ReadableRow(
        int(row.version or 0),
        served_content_sha256(row.value),
        row.agent,
        row.user_id,
        row.session_id,
        row.status,
        row.requires_review,
        trace,
        written,
    )


async def readable_version(input: MemoryGetInput, *, exact: bool = False) -> ReadableRow | None:
    """The row `memory.get` would serve the caller at `input.memory_key`, or None when it
    serves none; with `exact`, only a row stored under the input's own identity tuple.
    Nothing of the row is served, so no read exposure or sensitive-read audit is
    recorded."""
    import server.memory.store as memory_repo
    from server.core.ch import own_write_reads

    if input.memory_key.startswith("chunk:"):
        return None
    input = _within_read_scope(input)
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    with own_write_reads():
        row = await _point_lookup(identity, input, wide=not exact)
    return None if row is None else _readable(row)


async def readable_by_id(org: str, namespace: str, memory_id: str) -> ReadableRow | None:
    """What `live_row_by_id` finds for `memory_id` in `namespace`, as a `ReadableRow`."""
    row = await live_row_by_id(org, namespace, memory_id)
    return None if row is None else _readable(row)


async def live_row_by_id(org: str, namespace: str, memory_id: str) -> Any | None:
    """The live row `memory.get_by_id` would serve the caller for `memory_id` in
    `namespace`, or None: a tombstoned or absent row, one outside the request's read
    scope, or a row past its expiry. Nothing of the row is served, so no read receipt
    and no sensitive-read audit is recorded."""
    import server.memory.store as memory_repo

    row = await memory_repo.get_by_id(
        memory_id, org=org, namespace=namespace, fresh=True, scope=request_scope()
    )
    if row is None or protection.expired(row):
        return None
    return row


async def live_versions_by_ids(org: str, namespace: str, ids: list[str]) -> dict[str, int]:
    """The newest version of each of `ids` the caller reads by id in `namespace` now, in
    one statement; an id `readable_by_id` finds no row for is absent. Nothing of a row
    is served, so no read receipt and no sensitive-read audit is recorded."""
    import server.memory.store as memory_repo

    return await memory_repo.versions_by_ids(org, namespace, ids, scope=request_scope())


async def rows_by_keys(org: str, namespace: str, keys: list[str]) -> list[Any]:
    """The row of each of `keys` the caller reads in `namespace`, whichever agent, user
    or session wrote it, in one read: the row `memory.bulk_get` answers under the
    wildcard agent, inside the request's read scope. A key with no such row is absent.
    No receipt, audit row or exposure is recorded: the caller records what it serves."""
    import server.memory.store as memory_repo

    wide = memory_repo.Identity(org=org, namespace=namespace, agent="*")
    return await memory_repo.get_many_by_keys(wide, keys, scope=request_scope())


# The namespace's own rows: those stored under no user and no session.
_NAMESPACE_OWN = ReadFilters(scope="own_session", user_id=SENTINEL, session_id=SENTINEL)


async def namespace_rows_by_keys(org: str, namespace: str, keys: list[str]) -> list[Any]:
    """The served row of each of `keys` the namespace itself holds, under no user and no
    session, whichever agent wrote it, picked as `rows_by_keys` picks one. The request's
    read scope does not narrow it, so its answer is the same for every caller. A key held
    only by a user's or a session's row, by a row graded `high`, or by a row no read
    serves (a pending proposal) is absent. No receipt, audit row or exposure is
    recorded: the caller serves no value."""
    import server.memory.store as memory_repo

    wide = memory_repo.Identity(org=org, namespace=namespace, agent="*")
    rows = await memory_repo.get_many_by_keys(
        wide, keys, scope=_NAMESPACE_OWN, exclude_high_sensitivity=True
    )
    return [row for row in rows if row.status in SERVED_STATUSES]


async def namespace_head_versions(
    org: str, namespace: str, keys: list[str]
) -> dict[str, tuple[int, bool]] | None:
    """The version of the row `namespace_rows_by_keys` answers for each of `keys`, and
    whether a redaction rewrote it at that version, read with no part of its value: a
    row at a version read before, and not redacted, serves the value it served then.
    None under the Postgres authority (`head_versions_by_keys`): read the rows with
    `namespace_rows_by_keys`."""
    import server.memory.store as memory_repo

    # The same arguments as `namespace_rows_by_keys`: the two locate the same row.
    wide = memory_repo.Identity(org=org, namespace=namespace, agent="*")
    rows = await memory_repo.head_versions_by_keys(
        wide, keys, scope=_NAMESPACE_OWN, exclude_high_sensitivity=True
    )
    if rows is None:
        return None
    return {
        str(r["memory_key"]): (int(r["version"]), bool(r["redacted"]))
        for r in rows
        if r["status"] in SERVED_STATUSES
    }


async def handle_memory_get(
    input: MemoryGetInput, *, fallback_at_once: bool = False
) -> MemoryGetOutput:
    """memory.get. `fallback_at_once` is the op's: on ClickHouse it reads the any-agent row
    beside the own row and leaves that read running after an own-row hit, which a caller in
    process that bounds and awaits its reads must not have (`_point_lookup`)."""
    from server.operations import read_projection

    input = _within_read_scope(input)
    instants = past_time.instants_of(
        "memory.get",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        # the validator took a decimal string to an int
        version=None if input.version is None else int(input.version),
        stated_dates_only=input.stated_dates_only,
        todays={
            "follow": input.follow,
            "if_version": input.if_version is not None,
            "include_recall_breakdown": input.include_recall_breakdown,
            "include_shared": input.include_shared,
            "include_embedding_models": input.include_embedding_models,
            "with_entity_types": input.with_entity_types,
        },
    )

    # Resolve the field whitelist before the read so an unknown name is a 422 that cost no
    # statement; None = every field.
    keep = read_projection.resolve(
        MemoryGetOutput,
        list(input.fields or []),
        always=read_projection.GET_ALWAYS if instants is None else read_projection.GET_AT_ALWAYS,
    )
    if instants is not None:
        out = await _memory_get_at(input, instants)
        out._projection = keep
        return out
    from server.core.ch import own_write_reads

    with own_write_reads():  # the value a set/update just wrote
        out = await _handle_memory_get(input, fallback_at_once=fallback_at_once)
    out._projection = keep
    # An unchanged poll exposes no body. A per-item decision is recorded in no exposure
    # row, since the namespace's admins read the ledger's counts, and its item's list may
    # leave them out.
    if out.found and not out.unchanged and out.access != decision_mirror.PER_ITEM:
        from server.memory.app.query import _record_read_exposure

        _record_read_exposure("memory.get", input, [input.memory_key])
    return out


async def handle_memory_get_op(input: MemoryGetInput) -> MemoryGetOutput:
    """The memory.get op: `_memory_get_op`, with what it covered when it read the present
    (`present_read_coverage`). Its answer counts what the request's per-item scope leaves
    out when the scope counts (`per_item_scope.counting`), the per-item rows its label
    scopes leave out among it (`per_item_scope.counting_rows`), so a key whose row is left
    out answers as one no row holds."""
    from server.core.read_envelope import coverage_withhold
    from server.memory.app.memory_readers import reset_withheld, withheld_now

    reset_withheld()
    with per_item_scope.counting_rows(), per_item_scope.counting():
        out = await _memory_get_op(input)
    if out.coverage is None:
        out.coverage = present_read_coverage(int(out.found))
    if (held := withheld_now()) and out.coverage is not None:
        coverage_withhold(out.coverage, "readers", held)
    return out


async def _memory_get_op(input: MemoryGetInput) -> MemoryGetOutput:
    """`handle_memory_get`, and for a key the namespace holds no row of, the caller's own
    private note under it, else where it looked (`searched`). Only the op answers a note:
    a handler that reads a team's row in process never gets one."""
    out = await handle_memory_get(input, fallback_at_once=True)
    if out.found:
        return out
    another_time = any(v is not None for v in (input.as_of, input.known_as_of, input.version))
    notes: NotesRead = ""
    if not another_time and input.agent != "*":
        unread = MemoryGetOutput(found=False)
        note = await private_notes.beside("memory.get", functools.partial(_own_note, input), unread)
        if note is not None:
            # For a person who has none too: the team's ledger shows the budget of each call.
            # Last: the read of a note notes the shape of its own kind.
            note_budget_shape("private")
            if note.found:
                return note
        notes = "failed" if note is unread else "read"
    told = await searched.told(
        "memory.get", input.org, input.namespace, [input.namespace], notes=notes
    )
    if told.own != told.team:
        # The team's ledger does not say that this caller has notes to read.
        request_work.file_in(input.org, SENTINEL)
    out.searched = told.own
    return out


async def _own_note(input: MemoryGetInput) -> MemoryGetOutput | None:
    """The caller's private note about `input.namespace` under the key, read in their own
    namespace, where this call's rows are then filed; not `found` for a person who has none
    under it, None for a caller the notes are not for."""
    to = await private_notes.reach(input.org, input.namespace, if_room=True)
    if to is None:
        return None
    none = MemoryGetOutput(found=False)
    if not await private_notes.holds(to):
        return none
    heads = await private_notes.heads(input.org, to.home, [input.memory_key], team=to.team)
    if not heads:
        return none
    identity = {"agent": heads[0]["agent"], "user_id": SENTINEL, "session_id": SENTINEL}
    note = await handle_memory_get(input.model_copy(update={"namespace": to.home, **identity}))
    if not note.found:
        return none
    request_work.file_in(input.org, to.home)
    # An unchanged poll carries no tags to tell a private note by.
    note.private, note.private_to, note.namespace = True, to.team, to.home
    return note


async def _memory_get_at(input: MemoryGetInput, instants: Instants) -> MemoryGetOutput:
    """memory.get for another time: the answer comes from the key's version history. It
    leaves the receipt, the sensitive-read audit row and the exposure-ledger row a read
    leaves, and nothing else."""
    if input.memory_key.startswith("chunk:"):
        raise PastTimeUnsupportedError(
            "memory.get cannot answer for another time for a chunk key: a chunk keeps "
            "no version history. Send the key without the time field."
        )
    read = await past_time.read_keys(
        input.org,
        input.namespace,
        (input.agent, input.user_id, input.session_id),
        [input.memory_key],
        instants,
        stated_dates_only=input.stated_dates_only,
    )
    served = await past_time.served_answers(input.org, input.namespace, read.answers, instants)
    answer = served[input.memory_key]
    row = answer.row
    if row is not None and _row_unreadable(row, input.user_id):
        # The same answer as a key with no version then: the value and the verdict
        # would say a row the caller cannot read is there.
        from server.memory.app.memory_readers import note_withheld

        note_withheld(1)
        blank = past_time.unresolved(instants)
        verdict: Verdict = "no_recorded_assertion" if instants.settled else "pending"
        return MemoryGetOutput(found=False, verdict=verdict, coverage=blank.coverage)
    if answer.serves_value and row is not None:
        from server.memory.app.query import _record_read_exposure
        from server.memory.app.read_receipts import note_row

        if answer.high:
            await past_time.audit_high_reads(
                input.org, input.namespace, input.agent, [(input.memory_key, row)]
            )
        note_row(row, high=answer.high)
        _record_read_exposure("memory.get", input, [input.memory_key])
    return past_output(answer, read.coverage)


async def _audit_sensitive_get(
    input: MemoryGetInput, row: MemoryRow, namespace: str, governed_by: str
) -> None:
    """The `memory.sensitive_read` row of a read of a `high` row, filed under `namespace`.
    `governed_by`: the item of `input`'s namespace, a mirror, that the per-item decision
    read governs from, which the row names by its keyed hash (`decision_mirror.item_hmac`)
    so only a reader the decision is served to is served it
    (`audit_label.per_item_field`); '' for any other row."""
    if str(getattr(row, "sensitivity", "") or "") == "high":
        from server.observability import audit as _audit

        note_budget_shape("audited")
        await _audit.emit(
            "memory.sensitive_read",
            org=input.org,
            namespace=namespace,
            # The reader, from the token: a bulk or wildcard read names no agent.
            actor=writer_actor(input.agent),
            subject={
                "memory_key": input.memory_key,
                "memory_id": str(row.memory_id),
                **audit_label.per_item_field(
                    row,
                    namespace,
                    input.namespace,
                    decision_mirror.item_hmac(input.namespace, governed_by),
                ),
            },
        )


_NAMES_FIELDS: Final = frozenset({"names_replaced", "names_replaced_more"})


def _serves_names(input: MemoryGetInput) -> bool:
    return not input.fields or not _NAMES_FIELDS.isdisjoint(input.fields)


def _prepare_names(input: MemoryGetInput) -> None:
    """Have the list of replaced decisions built beside the row's read."""
    if _serves_names(input):
        names_replaced.prepare(input.org, input.namespace)


async def _names_replaced(input: MemoryGetInput, row: MemoryRow) -> names_replaced.RowMarks:
    if not _serves_names(input):
        return names_replaced.RowMarks()
    return await names_replaced.row_marks(input.org, row, op="memory.get")


async def _counted_row(row: MemoryRow, *, followed: bool) -> MemoryRow:
    """`row` with the usage totals `memory.get` serves; nothing else in its gather reads a
    counter."""
    import server.memory.store as memory_repo

    if followed:
        return row  # a followed canonical carries its totals
    if not reads_usage_totals():
        return row  # a Postgres head carries its folded counters
    [counted] = await memory_repo.overlay_usage_totals_many([row])
    return counted


async def _recall_breakdown_rows(
    input: MemoryGetInput, row: MemoryRow
) -> list[dict[str, Any]] | None:
    """The recall breakdown's rows, keyed on the key's live rows inside the reader's
    scope: an agent read puts its event on the newest copy of the key in its own scope,
    which need not be the row this read resolved. A reader narrowed to one user never
    counts another's copy. None without the breakdown, or when the read failed."""
    if not input.include_recall_breakdown:
        return None
    from server.memory.store.served import served_by_agent

    try:
        return await served_by_agent(row.org, row.namespace, row.memory_key, scope=request_scope())
    except Exception as e:  # noqa: BLE001 — the served figures are optional detail on memory.get
        degradations.partial("memory.get", "served_unread", e)
        log.warning("served lookup failed (non-fatal): %s", e)
        return None


async def _handle_memory_get(
    input: MemoryGetInput, *, fallback_at_once: bool = False
) -> MemoryGetOutput:
    # Chunk-prefixed keys come from memory.search chunk hits; route to
    # loom.memory_chunks (with ±1 neighbors), not loom.memory.
    if input.memory_key.startswith("chunk:"):
        return await _get_chunk_with_neighbors(input)

    identity, row = await _read_row(input, fallback_at_once)
    from server.memory.app.memory_readers import note_withheld
    from server.memory.domain.memory_readers import blocks, caller_principals, readers_of
    from server.memory.store.reads import get_shared_by_key

    principals = caller_principals(input.user_id)
    blocked = row is not None and blocks(readers_of(row), principals)
    if blocked:
        note_withheld(1)
        row = None
    if row is None:
        shared = await get_shared_by_key(
            input.org,
            input.namespace,
            input.memory_key,
            principals,
            agent=input.agent,
        )
        if shared is not None and not blocks(readers_of(shared), principals):
            return await _row_get(input, identity, shared)
    if blocked:
        return MemoryGetOutput(found=False)
    if row is not None:
        return await _row_get(input, identity, row)
    if (per_item := await _per_item_get(input, fallback_at_once)) is not None:
        return per_item
    return await _get_miss(identity, input.memory_key)


async def _read_row(input: MemoryGetInput, fallback_at_once: bool) -> tuple[Any, MemoryRow | None]:
    """The identity `input` reads and the row its point lookup finds there."""
    import server.memory.store as memory_repo

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    _prepare_names(input)
    row = await _point_lookup(
        identity,
        input,
        fallback_at_once=fallback_at_once,
        own_kept=per_item_scope.current().own_kept,
    )
    return identity, row


async def _row_get(
    input: MemoryGetInput,
    identity: Any,
    row: MemoryRow,
    *,
    audited_in: str = "",
    governed_by: str = "",
) -> MemoryGetOutput:
    """memory.get's answer of the row its point lookup found; its sensitive read is audited
    under `audited_in`, else the namespace read. `governed_by`: the item of the namespace
    read that a per-item decision there governs from, whose words alone it serves
    (`_item_words`) and which its sensitive read's audit row names."""
    # `follow` serves the canonical a duplicate points to.
    resolved_from: str | None = None
    if input.follow:
        from server.memory.app.query import follow_duplicate

        row, resolved_from = await follow_duplicate(input, row)
    if not await per_item_marks.served(input.org, input.namespace, [row]):
        return await _get_miss(identity, input.memory_key)

    # The caller holds this version already; say so and stop.
    # No body, no sensitive-read audit (nothing was read out), no breakdown. The class is
    # the row's own, as a read that reads no people names it, so the fence reads a copied
    # row's type as copied.
    if input.if_version is not None and int(row.version or 0) == int(input.if_version):
        return MemoryGetOutput(
            found=True,
            unchanged=True,
            memory_id=str(row.memory_id),
            version=row.version,
            memory_type=row.memory_type,
            updated_at=getattr(row, "updated_at", None) or row.created_at,
            pinned=bool(getattr(row, "pinned", False)),
            source_class=fenced_class(row.source_class),
        )

    await _audit_sensitive_get(input, row, audited_in or input.namespace, governed_by)

    # content_sha256 isn't stored on loom.memory; compute from canonical
    # JSON so the wire shape matches the SDK precondition.
    sha = served_content_sha256(row.value)
    from server.memory.app.read_receipts import note_row

    note_row(row)  # past the unchanged poll: this answer carries the row
    from server.memory.app.query import _canonical_keys_for_rows

    canonical = await _canonical_keys_for_rows(input.org, input.namespace, [row])
    duplicate_of = duplicate_of_shown(row, canonical.get(input.memory_key))
    from server.memory.app.code_link_reads import head_of
    from server.memory.app.event_ref_reads import events_of
    from server.memory.app.instructions import instruction_refs_of
    from server.memory.app.served_superseded import shown_successors

    wants_events = not input.fields or "events" in input.fields
    wants_refs = not input.fields or "instruction_refs" in input.fields
    # A decision's use guidance reads the row's upstream state.
    wants_upstream = (
        not input.fields
        or "upstream_changes" in input.fields
        or (row.memory_type == "decision" and "use_guidance" in input.fields)
    )

    async def code_states() -> dict[StoredAt, CodeStateOut]:
        if not (wants_states(input.fields) or wants_dependencies(input.fields)):
            return {}
        return await read_states("memory.get", input.org, [row], within_s=None)

    async def events() -> list[EventRef]:
        return await events_of(input.org, head_of(row)) if wants_events else []

    async def instruction_refs() -> list[InstructionRef]:
        if not wants_refs:
            return []
        return await instruction_refs_of(
            input.org, row.namespace, str(row.memory_id), sha, op="memory.get"
        )

    async def upstream() -> RowUpstream:
        if not wants_upstream:
            return RowUpstream([], 0)
        return await upstream_changes(input.org, row, scope=request_scope(), op="memory.get")

    (
        successors,
        states,
        served_events,
        refs,
        (upstream_read, replaced, counted, agent_rows),
        trust,
    ) = await asyncio.gather(
        shown_successors(input.org, input.namespace, [row]),
        code_states(),
        events(),
        instruction_refs(),
        # Nested: `gather` is typed for six awaitables at most.
        asyncio.gather(
            upstream(),
            _names_replaced(input, row),
            _counted_row(row, followed=resolved_from is not None),
            _recall_breakdown_rows(input, row),
        ),
        row_trust(
            input.org,
            row,
            input.fields,
            with_reviews=input.include_reviews,
            guidance_op="memory.get",
        ),
    )
    recall_by_agent: list[_RecallByAgent] = []
    served: dict[str, Any] = {}
    if agent_rows is not None:
        served = served_totals(agent_rows, counted.recall_count, counted.last_recalled_at)
        recall_by_agent = [
            _RecallByAgent(agent=str(r["agent"]), count=int(r["n_30d"]), last_at=r["last_at"])
            for r in sorted(agent_rows, key=lambda r: -int(r["n_30d"]))
            if int(r["n_30d"]) > 0
        ]
    out = row_output(
        counted,
        sha=sha,
        canonical_key=(
            str(row.memory_key) if resolved_from is not None else canonical.get(input.memory_key)
        ),
        duplicate_of=duplicate_of,
        superseded_by=successors.get(str(row.memory_id), ""),
        events=served_events,
        resolved_from=resolved_from,
        conflict_verdict=verdict_from_status(row.status, duplicate_of),
        recall_by_agent=recall_by_agent,
        instruction_refs=refs,
        upstream_changes=upstream_read.changes,
        upstream_changes_more=upstream_read.more,
        names_replaced=list(replaced.marks),
        names_replaced_more=replaced.more,
        label=await labels.view_of(input.org, row, disclosable=True),
        **served,
    )
    set_states([(out, row)], states)
    set_dependencies(out, row, states)
    apply_row_trust(out, trust, upstream_state=upstream_read.state)
    if governed_by:
        _item_words(out, trust, input.namespace, governed_by)
    await asyncio.gather(
        mark_protected(input.org, [(out, row)]), _read_flagged_fields(input, row, sha, out)
    )
    return out


async def _per_item_get(input: MemoryGetInput, fallback_at_once: bool) -> MemoryGetOutput | None:
    """memory.get of a key the namespace holds no row at, for a read that serves per-item
    content: the namespace's per-item decision at the key, read in its mirror once the
    list of the item it governs from admits the caller (`decision_mirror.by_key`), audited
    under the namespace naming that item, with `access: per_item`, no label view and a
    citation of that item alone, at its address in the namespace (`served_citation`),
    since either would name the mirror, and its quote and check flags only when said in
    that item (`_item_words`); None for any other key and every refusal, which answers as
    the namespace's miss."""
    found = await decision_mirror.by_key(input.org, input.namespace, input.memory_key)
    if found is None:
        return None
    mirror, item = found
    in_mirror = input.model_copy(update={"namespace": mirror})
    identity, row = await _read_row(in_mirror, fallback_at_once)
    if row is None:
        return None
    out = await _row_get(in_mirror, identity, row, audited_in=input.namespace, governed_by=item)
    if not out.found:
        return None
    out.access, out.label = decision_mirror.PER_ITEM, None
    out.source_resource_id = decision_mirror.served_citation(
        out.source_resource_id, mirror, input.namespace, item
    )
    return out


def _item_words(
    out: MemoryGetOutput | MemoryGetByIdOutput, trust: RowTrust, mirror: str, item: str
) -> None:
    """Keep on `out`, a per-item decision of `mirror` read alone, the words of `item`, the
    item it governs from, alone, as `trust` read where its quote and its proposed revision
    were said (`keep_item_words`), as a search hit and a review queue row of it keep
    them."""
    fields = trust.fields
    keep_item_words(
        out,
        quoted=fields.quote_source if fields is not None else None,
        stated=fields.revision_source if fields is not None else None,
        mirror=mirror,
        item=item,
    )


async def _read_flagged_fields(
    input: MemoryGetInput, row: MemoryRow, sha: str, out: MemoryGetOutput
) -> None:
    """The fields memory.get answers only when a flag asks, each from one more keyed read
    about the row it serves; the reads run at once."""

    async def embedding_models() -> None:
        # The vectors of the served row's own key, under the identity the read resolved,
        # that are of its text.
        out.embedding_models = await vector_models(
            input.org, row.namespace, key_in_namespace(row), sha
        )

    async def shared() -> None:
        # Keyed as memory.demote keys the copy it removes: the namespace and the key.
        copy = await fetch_shared(input.org, row.namespace, str(row.memory_key))
        out.shared = copy is not None and copy["tombstoned_at"] is None

    reads: list[Awaitable[None]] = []
    # None read for a field list that leaves its field out.
    if input.include_embedding_models and (not input.fields or "embedding_models" in input.fields):
        reads.append(embedding_models())
    if input.include_shared:
        reads.append(shared())
    if input.with_entity_types and (not input.fields or "entity_types" in input.fields):
        reads.append(_read_entity_types(out, input.org, row, op="memory.get"))
    await gather_or_cancel(*reads)


async def _read_entity_types(
    out: MemoryGetOutput | MemoryGetByIdOutput, org: str, row: MemoryRow, *, op: str
) -> None:
    """`out.entity_types`: the served type of each entity of `row.entities` that has one,
    in the namespace that holds the row, from one vote (`facts.memory_entity_types`). A
    labelled row's is its target: its derived shadow registers no type, and a vote there
    would read the shadow's rows past the request's label scope."""
    from server.memory.app.facts import memory_entity_types

    entities = public_entities(row.entities)
    out.entity_types = await memory_entity_types(
        org, naming.target_of(row.namespace), entities, op=op
    )
    out._entity_types_read = True


_PIN_DISCLOSURE_TEXT: Final = (
    "memory.pin publishes nothing: disclose a memory with memory.set or memory.update_by_id."
)


async def handle_memory_pin_op(input: MemorySetInput) -> MemorySetOutput:
    """memory.pin over the wire: its label is computed as memory.set's is
    (`write.handle_memory_set_op`), and a pin of a kind's row is refused a label stored
    apart as its write is. It shares memory.set's input but publishes nothing: a
    disclosure field is refused, 422, before anything is read."""
    if sent := disclosure_sent(input):
        raise ValidationError(_PIN_DISCLOSURE_TEXT, field=sent[0])
    input._kind_row = labels.is_kind_row(input.memory_type, input.tags)
    return await handle_memory_pin(input, labelled=True)


async def handle_memory_pin(input: MemorySetInput, *, labelled: bool = False) -> MemorySetOutput:
    """Explicit-save variant. Forces `pinned=True`; otherwise shares the
    `memory.set` write path, `labelled` as it takes it. A pin of the live value keeps
    each of the row's source trace, class and resource id its request does not change
    (`write._stored_source`): it states nothing about where the text came from."""
    input.pinned = True
    input._pin_op = True
    return await handle_memory_set(input, op=MEMORY_PIN, retry_what="the pin", labelled=labelled)


async def handle_memory_unpin(input: MemoryUnpinInput) -> MemoryUnpinOutput:
    """Lift a pin by writing one full carried-forward RMT version row."""
    import server.memory.store as memory_repo

    ch = get_client()
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # The caller's user's rows only, as memory.delete reads them: another user's newer
    # row of the key neither hides the caller's own nor is unpinned in its place.
    scope = user_scope(input.user_id)
    if scope is None:
        return MemoryUnpinOutput(unpinned=False, reason="not_found")
    # The version the caller is served under the target or its derived shadow, its own
    # writes included; a version it is not served answers as a missing key.
    own = writer_actor() or ""
    existing = (
        await labels.key_pair(identity, input.memory_key, scope=scope, own_actor=own)
    ).served
    if existing is None and identity.agent != "*":
        existing = (
            await labels.key_pair(
                identity.model_copy(update={"agent": "*", "session_id": "*"}),
                input.memory_key,
                scope=scope,
                own_actor=own,
            )
        ).served
        if existing is not None and not same_user(existing, identity):
            existing = None
    if existing is None:
        return MemoryUnpinOutput(unpinned=False, reason="not_found")
    assert_own_row(existing, op="memory.unpin")
    # Read again and written under the key's lock, as a pin and a resolver write are: a
    # retirement landing between the read and the unpinned copy would be written over.
    from server.memory.store.key_write_lock import key_lock_for

    async with key_lock_for(
        input.org,
        existing.namespace,
        existing.agent,
        existing.user_id,
        existing.session_id,
        existing.memory_key,
        what="the unpin",
        operation="memory.unpin",
    ):
        head = await memory_repo.get_by_id(
            str(existing.memory_id),
            org=input.org,
            namespace=existing.namespace,
            at_key=key_in_namespace(existing),
            scope=scope,
            fresh=True,
            strong=True,
            own_actor=own,
        )
        if head is None or head.namespace != existing.namespace:
            return MemoryUnpinOutput(unpinned=False, reason="not_found")
        if not bool(getattr(head, "pinned", False)):
            return MemoryUnpinOutput(
                unpinned=False, reason="not_pinned", memory_id=str(head.memory_id)
            )
        version = version_over(head)
        row = memory_repo.build_memory_version_row(
            head, version=version, updated_at=memory_repo.written_now(), pinned=False
        )
        await memory_repo.insert_versions_over_heads([row], [head], ch=ch)
    return MemoryUnpinOutput(unpinned=True, memory_id=str(head.memory_id), version=version)


def note_webhook_shape() -> None:
    """The shape of a delete announced to a webhook: `webhook_kinds` when its tombstone,
    or an earlier write of the call, recomputed hypotheses (`lifecycle.hear_kind_changes`
    noted `kinds`), since the last shape noted is the one judged."""
    kinds = current_budget_shape() in ("kinds", "webhook_kinds")
    note_budget_shape("webhook_kinds" if kinds else "webhook")


def delete_audit_subject(input: MemoryDeleteInput, response: Any) -> dict[str, Any]:
    """What a memory.delete's audit row records: the input as the default subject shapes
    it, and whether the call tombstoned a row, that tombstone's version, as decimal text,
    and the agent and session of the row it removed, which `loom restore-carry export`
    ties the call to (`restore_carry._called`), and the same of the caller's own kept row
    when the call tombstoned it too. The input alone when the answer is not one."""
    from server.observability import audit

    subject = audit.input_subject(input)
    if isinstance(response, Mapping) and isinstance(response.get("tombstoned"), bool):
        subject["tombstoned"] = response["tombstoned"]
        subject["version"] = str(int(response["version"]))
        subject["removed_agent"] = str(response.get("removed_agent", ""))
        subject["removed_session_id"] = str(response.get("removed_session_id", ""))
        if kept := int(response.get("kept_version") or 0):
            subject["kept_version"] = str(kept)
            subject["kept_agent"] = str(response.get("kept_agent", ""))
            subject["kept_session_id"] = str(response.get("kept_session_id", ""))
    return subject


def _removal(path: str, row: Any, body: dict[str, Any]) -> Any:
    """The governance removal of `row`'s key on `path`, filed under the identity of `row`
    (a stored row, or the identity a key was looked up under) and its target, the name the
    caller asked for whichever name the key's versions are stored under. The tombstone
    writes its record once admitted (`_write_tombstone_row`): in its commit under Postgres,
    inside the write fence on ClickHouse."""
    return governance_journal.removal(
        path,
        org=row.org,
        namespace=naming.target_of(row.namespace),
        body=body,
        actor=writer_actor(),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        at_store_write=True,
    )


@contextmanager
def _no_record_unless_sent() -> Iterator[None]:
    """Around what writes a removal's tombstones (`_write_tombstone_row`), each of which
    its record must precede. An error out of it means no tombstone was sent, or the
    record is in already (written inside the write fence before the first send, or in a
    tombstone's own Postgres commit), so the record still pending is dropped
    (`removed_nothing`) and the way out does not write it for a version that stayed: a
    moved head, a protection placed since the removal's check, a lease not taken, a
    cancel."""
    try:
        yield
    except BaseException:
        governance_journal.removed_nothing()
        raise


def _says_nothing_changed(e: BaseException) -> bool:
    """Whether `e` answers that its call changed nothing: a refusal (a 4xx), or a
    governance record that could not be written (GovernanceOutboxUnavailable)."""
    return isinstance(e, GovernanceOutboxUnavailable) or (
        isinstance(e, LoomServerError) and e.status_code < 500
    )


def _partly_removed() -> BackendUnavailableError:
    """The answer of a delete whose removal of a later version was refused, or whose
    record could not be written, once an earlier version went: a plain 503, not that
    answer, which says nothing changed (`_says_nothing_changed`)."""
    return BackendUnavailableError(
        "The delete removed the version it was served, but another version of the key "
        "stays: its removal was refused or its governance record could not be written. Retry."
    )


async def handle_memory_delete_op(input: MemoryDeleteInput) -> MemoryDeleteOutput:
    """memory.delete over the wire: `handle_memory_delete` with the caller's own kept row of
    the key (`reach_own_kept`). A delete made in process reaches none."""
    return await handle_memory_delete(input, reach_own_kept=True)


async def handle_memory_delete(
    input: MemoryDeleteInput, *, expected_version: int | None = None, reach_own_kept: bool = False
) -> MemoryDeleteOutput:
    """Refuse the exact live value, then carry it into a higher-version tombstone.

    The complete row remains available for history; ordinary reads exclude its
    tombstone, and later intake cannot restore the removed content.

    `expected_version` is the head its caller resolved (the forget step of
    memory.set_from_messages, and memory.apply under Postgres): the key is read under the
    call's exact identity, 409 when its live head is another version, and only the chunks of
    the removed value that no other served row of the key inside the request's read scope
    holds are retired, as memory.delete_version retires them.

    A delete served a person's kept version removes that version alone. While a version of
    its key stays live, the shared one, only the kept version's own vectors and chunks go:
    the key's run ledger, record and summaries are the shared version's.

    With `reach_own_kept` (the memory.delete op), a caller that reads as a person also
    deletes its own row of the key that a write kept for that person under the same agent
    and session, filed under the person's user (`_own_kept_row`), with the user's row or
    instead of it when that user holds no row the caller is served, whether or not the
    client made the call on its own (`X-Loom-Read: automatic`). That row is a kept version,
    so it goes alone, as above. When the user holds no row the caller is served, the delete
    first takes the versions of the user's key the caller is not served, as a delete of a
    missing key does, so the kept row's removal judges the key, and the summaries that cite
    it, once by what stays. A delete made in process (the forget step of
    memory.set_from_messages, a session's superseded procedures, memory.apply) reaches no
    kept row.

    A version of the key the caller is not served, under either name, goes on the request
    and before the answer, as private work (`_delete_unserved`): the request sends and
    counts what the same delete over none of them does, and only its time grows with
    them. No refusal judges such a version: one only a person may delete stays, unnamed,
    and so does one whose removal fails, logged for the operator from no request.

    Every refusal (a 4xx: the head at another version, a lock, a row that is not the
    caller's, a memory only a person may delete) is raised before the first tombstone is
    sent, so a caller reads one as nothing removed (`pipeline._refused`). One met once a
    version went, by a later version's tombstone (a protection placed since its check),
    answers a plain 503 (`_partly_removed`).
    """
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    delete_scope = user_scope(input.user_id)
    if delete_scope is None:
        return _nothing_deleted(input.user_id)
    # The key's versions under the target and its derived shadow: the caller deletes the
    # one it is served, its own writes included, and the rest but a kept version go with it
    # unannounced. Over the wire, a caller that reads as a person deletes its own kept row
    # of the key too, which only a read that carries `own_kept` serves
    # (`per_item_scope._reads_back_own_saves`, `_own_kept_row`): the row is that caller's
    # own write.
    own = writer_actor() or ""
    with traced("ch.query.memory.precheck", op="tombstone_lookup"):
        # A strong read: a delete right after a set must not no-op on a replica lag miss.
        pair = await labels.key_pair(identity, input.memory_key, scope=delete_scope, own_actor=own)
    # A kept version is its person's: a delete served none never removes one unseen.
    existing, unserved, asked = pair.served, list(pair.unserved()), identity
    served_kept = pair.serves_kept
    if existing is None and identity.agent != "*" and expected_version is None:
        # A delete names a key, not the identity that wrote it (hooks write under their own
        # agent/session; a chat client deleting the key holds another), and an exact-identity
        # miss would read as success. Look namespace-wide, over the versions served alone.
        wide = memory_repo.Identity(
            org=input.org,
            namespace=input.namespace,
            agent="*",
            user_id=input.user_id,
            session_id="*",
        )
        pair = await labels.key_pair(wide, input.memory_key, scope=delete_scope, own_actor=own)
        # '-' opens the wide form's user axis; another user's row is not ours.
        ours = [r for r in pair.unserved() if same_user(r, identity)]
        existing, served_kept = pair.served, pair.serves_kept
        if existing is not None and not same_user(existing, identity):
            existing = None
        unserved, asked = _distinct_heads([*unserved, *ours]), wide
    # The caller's own kept row of the key, filed under its person's user (`_own_kept_row`).
    own_kept = caller_own_kept(current_auth(), own) if reach_own_kept else None
    kept_row = None
    if own_kept is not None:
        kept_row = await _own_kept_row(identity, input.memory_key, own_kept, strong=True)
    user_serves_none = existing is None and kept_row is not None
    if user_serves_none:
        existing, kept_row, served_kept = kept_row, None, True
    held_by = None if existing is None else _identity_of(existing)
    if served_kept:
        # A kept version goes alone: no other version of its key is read to go with it.
        pair = _ALONE
    elif held_by is not None and held_by != identity:
        # A read under the wildcard agent holds one head a name, maybe another identity's:
        # the versions the delete removes with the served one are its identity's.
        pair = await labels.key_pair(held_by, input.memory_key, scope=delete_scope, own_actor=own)
    if existing is None:
        if expected_version is None and unserved:
            await _delete_unserved(unserved, asked)
        held = (
            ""
            if expected_version is not None
            else await _held_by_another_user(identity, input.memory_key, strong=True)
        )
        session = named(input.session_id, wildcard=True) if identity.agent == "*" else None
        return _nothing_deleted(input.user_id, held, session)
    if expected_version is not None:
        assert_head_at(existing, expected_version)
    # Every refusal, of either row, before the first tombstone. The caller's own kept row
    # holds its person's kept entry (`_own_kept_row`): a kept version, which goes alone.
    removals = [(existing, pair, served_kept, await _removable(existing, pair, kept=served_kept))]
    if kept_row is not None:
        removals.append((kept_row, _ALONE, True, await _removable(kept_row, _ALONE, kept=True)))
    unserved_gone = False
    if user_serves_none and unserved:
        # Before the kept row's tombstone, so its removal judges the key by what stays.
        unserved_gone = await _delete_unserved(unserved, asked, judge=False)
    done = await _tombstone_removals(
        removals, only_its_chunks=expected_version is not None, unserved_gone=unserved_gone
    )
    return MemoryDeleteOutput(
        tombstoned=True,
        version=done[0][0],
        removed_agent=existing.agent,
        removed_session_id=existing.session_id,
        kept_version=0 if kept_row is None else done[1][0],
        kept_agent="" if kept_row is None else kept_row.agent,
        kept_session_id="" if kept_row is None else kept_row.session_id,
        dependents_tombstoned=sum(d[1] for d in done),
        dependents_downgraded=sum(d[2] for d in done),
    )


async def carry_tombstone(
    existing: Any,
    *,
    expire_reason: str,
    trace: str,
    before: datetime,
    types: Mapping[str, Removed],
    cleared: bool = False,
    own_type: bool = True,
    summaries: bool = True,
    swept: Mapping[str, Removed] | None = None,
) -> None:
    """`loom restore-carry`'s tombstone of `existing`, a restored copy's head older than a
    delete it carries: with the apply's `trace`, and a sweep's marker as `expire_reason`
    for a sweep's, what was derived from it retired strictly, as the delete retired it
    (`_carried_retire`, where the delete's time `before` bounds the chunks of a version
    the copy lacks, and `types`, those of the rows its deletes removed, each with its last
    delete, the records and runs, and `swept`, the kinds whose records its sweeps retired,
    those records; with `cleared`, clears' and sweeps', its search rows and those records
    alone, and without `own_type`, when a clear or a sweep was the first of them to remove
    `existing`, those but its own type's records, and without `summaries`, when only clears
    and sweeps removed it or a later row, those but the summaries built from the key), and
    no announcement:
    receivers heard of the delete when it was made. The refusal is the apply's to write.
    The namespace's protection judged the delete when the store made it, so the apply, no
    person's own call, writes the tombstone past it; it judges the summaries built from the
    key as an agent's delete, which flags a protected one and leaves it."""
    version = version_over(existing)
    with protection.exempt("restore"):
        await _write_tombstone_row(
            existing, version=version, trace=trace, expire_reason=expire_reason
        )
    await _carried_retire(
        existing,
        version=version,
        trace=trace,
        before=before,
        types=types,
        cleared=cleared,
        own_type=own_type,
        summaries=summaries,
        swept=swept,
    )


async def retire_tombstoned(
    tombstone: Any,
    *,
    before: datetime,
    types: Mapping[str, Removed],
    cleared: bool = False,
    own_type: bool = True,
    summaries: bool = True,
    swept: Mapping[str, Removed] | None = None,
) -> None:
    """Retire what was derived from the row `tombstone` removed, the tombstone holding its
    columns, strictly and as its trace's delete retired it (`_carried_retire`, where the
    delete's time `before` bounds the chunks of a version the copy lacks, `types` the
    records and runs, `swept` the records its sweeps retired, `cleared` keeps all but its
    search rows and those, and without `own_type` its own type's records and its summaries
    stay): `loom restore-carry` finishes a tombstone an earlier apply wrote and stopped
    after."""
    await _carried_retire(
        tombstone,
        version=tombstone.version,
        trace=tombstone.source_trace,
        before=before,
        types=types,
        cleared=cleared,
        own_type=own_type,
        summaries=summaries,
        swept=swept,
    )


async def retire_headless(
    key: tuple[str, str, str, str, str, str],
    memory_types: Mapping[str, Removed],
    *,
    version: int,
    before: datetime,
    checked: bool,
    apply: bool,
    head: Any = None,
    summaries: bool,
    unjudged: frozenset[IdentityKey] = frozenset(),
    cleared: bool = False,
    whole_by: datetime | None = None,
    swept: Mapping[str, Removed] | None = None,
) -> int:
    """What the deletes of `key` retired, the last of them tombstoning it at `version` and
    `before` (naive UTC, to the second), a memory.delete_version when `checked` (the
    newest of them that retired chunks: a clear retired none), and a memory.delete by
    `whole_by`, which retired every chunk of its user's key then, when a
    restored copy holds no live row of the value they removed: a backup that copied
    loom.memory before the key was written and the derived tables after, or the derived
    tables before a delete and loom.memory after it, holds rows of a value the copy lacks,
    which search serves without a head, and so does one whose loom.memory holds a later
    write of the key, its live `head`, which keeps its own. As `_retire_derived` retires
    them, strictly, and none a later write made but in the last delete's own second, which
    its time names no closer: the key's search rows below `version`; its user's memory.set
    chunks created by `before` that no live head of the copy writes
    (`retire_unheaded_chunks`); by the deleted rows' `memory_types`, each bounded by the
    last delete that removed a row of it, a kind's active records its writer wrote below
    that delete's version and a procedure's runs recorded by its time, and so a kind's
    records below the last of its sweeps that retired them (`swept`); and, with
    `summaries`, the live search rows of the summaries built from the key that
    the copy holds tombstoned, as the delete tombstoned them
    (`retire_tombstoned_dependents`). The `unjudged` summaries, live in a copy a backup
    took between the delete's tombstone and its judgement of them, are judged as the delete
    judged them (`downgrade_consolidated_dependents`). Deletes that were all clears and
    sweeps (`cleared`) retired the search rows alone, as `memory.clear` does
    (`bulk_tombstone_scope`), and the records those sweeps did, as a sweep's tombstones do
    (`tombstone_cascade_by_ids`).
    Without `apply`, counted and left. Returns how many rows the copy held. `loom
    restore-carry` runs it on the ClickHouse authority only."""
    import server.memory.store as memory_repo

    org, namespace, agent, user_id, session_id, memory_key = key
    ch = get_client()
    live = await memory_repo.live_rows_for_keys([key], ch=ch, sequential=True, columns=("version",))
    vectors = sum(int(r.get("version") or 0) < version for r in live)
    if vectors and apply:
        ts = datetime.now(UTC).replace(tzinfo=None)
        await memory_repo.tombstone_embeddings_for_key(*key, ts=ts, version=version, ch=ch)
    held = 0
    if summaries:
        held = await memory_repo.retire_tombstoned_dependents(
            org, namespace, memory_key, ch=ch, apply=apply
        )
    last = max((d.version for d in memory_types.values()), default=0)
    if unjudged and apply:
        held += sum(
            await memory_repo.downgrade_consolidated_dependents(
                org,
                namespace,
                memory_key,
                ch=ch,
                strict=True,
                carried=memory_repo.CarriedDelete(key, last, unjudged),
            )
        )
    elif unjudged:  # but one no apply can write: it stays, unless it is tombstoned
        quoting = await memory_repo.refused_heads(list(unjudged), ch=ch)
        gone = await memory_repo.deleted_with_source(key, last, quoting, ch=ch)
        held += len(unjudged) - len(quoting.keys() - gone)
    chunks = 0
    if not cleared:
        chunks = await retire_unheaded_chunks(
            key, before=before, checked=checked, apply=apply, head=head
        )
    if not cleared and checked and whole_by is not None:
        chunks += await retire_unheaded_chunks(
            key, before=whole_by, checked=False, apply=apply, head=head
        )
        if not apply:  # counted once: what both select, no live head's by the earlier time
            chunks -= await retire_unheaded_chunks(
                key, before=min(before, whole_by), checked=True, apply=False, head=head
            )
    target = naming.target_of(namespace)  # the key's records and runs are under its target
    for schema, below in sorted(_schema_bounds(memory_types, swept or {}).items()):
        held += await memory_repo.close_writer_records(
            org,
            target,
            memory_key,
            (agent, user_id, session_id),
            schema=schema,
            version=below,
            apply=apply,
            ch=ch,
        )
    if (procedure := memory_types.get("procedural")) is not None:
        held += await memory_repo.delete_procedure_runs_before(
            org, target, memory_key, procedure.at, apply=apply, ch=ch
        )
    return int(vectors) + chunks + held


def _schema_bounds(*types: Mapping[str, Removed]) -> dict[str, int]:
    """The record schema of each kind among `types`, with the version its records close
    below: that of the last delete or sweep that removed a row of a kind of it."""
    bounds: dict[str, int] = {}
    for t, removed in (item for each in types for item in each.items()):
        if t in KIND_TYPES:
            schema = KINDS[t].schema
            bounds[schema] = max(bounds.get(schema, 0), removed.version)
    return bounds


async def retire_unheaded_chunks(
    key: tuple[str, str, str, str, str, str],
    *,
    before: datetime,
    checked: bool,
    apply: bool,
    head: Any = None,
) -> int:
    """The memory.set chunks of `key`'s user, and those of none, created by `before`
    (naive UTC, to the second) that no live head of a restored copy writes
    (`copy_heads_chunks`, `head` the copy's live head of `key` when it holds a later
    one), retired strictly: those of a value of the key the copy lacks,
    which a backup that copied loom.memory before the value was written and the chunk
    table after holds, and a delete of the key by `before` retired. A memory.delete
    retired every chunk of the key's user, and its carry keeps those search serves; a
    memory.delete_version (`checked`) retired only the removed value's, and its carry
    keeps those of every live head, served or not. Without `apply`, counted and left.
    Returns how many."""
    from server.memory.app import set_chunks as _set_chunks

    org, namespace, _agent, user_id, _session_id, memory_key = key
    return await _set_chunks.tombstone_set_chunks(
        org=org,
        namespace=namespace,
        memory_key=memory_key,
        user_id=str(user_id or "-"),
        keep=await _set_chunks.copy_heads_chunks(key, head, unserved=checked),
        ch=get_client(),
        strong=True,
        apply=apply,
        before=before,
    )


async def _retire_records(
    row: Any,
    *,
    schema: str,
    version: int,
    carried: tuple[int, datetime] | None,
) -> None:
    """The records of `schema` at the key of `row`, under its target whichever name the row
    is stored under, which a delete removed: each one whose writer has no live row of the
    kind there, or, for a delete `loom restore-carry` carries (`carried`), the row's
    writer's below the delete's `version`, as a delete of its row then closed them
    (`close_writer_records`), and as a sweep's tombstones do (`tombstone_cascade_by_ids`).
    A copy whose derived tables a backup read after a later write of the key holds that
    write's record, which the delete never closed, and its row only in the history."""
    import server.memory.store as memory_repo

    ch = get_client()
    target = naming.target_of(row.namespace)
    if carried is None:
        await memory_repo.tombstone_kind_records(
            row.org, target, [row.memory_key], schema=schema, version=version, ch=ch
        )
        return
    writer = (row.agent, row.user_id, row.session_id)
    await memory_repo.close_writer_records(
        row.org,
        target,
        row.memory_key,
        writer,
        schema=schema,
        version=version,
        apply=True,
        ch=ch,
    )


async def _carried_retire(
    row: Any,
    *,
    version: int,
    trace: str | None,
    before: datetime,
    types: Mapping[str, Removed],
    cleared: bool = False,
    own_type: bool = True,
    summaries: bool = True,
    swept: Mapping[str, Removed] | None = None,
) -> None:
    """`_retire_derived` of a delete `loom restore-carry` carries, strict, bounded as the
    delete was by its version, which its trace names, and its time `before`: a backup that
    copied the derived tables after a later write of the key holds that write's rows live.
    The records go by `types`, those of the rows its deletes removed, each by its own last
    delete, as well as the copy's head's: a head older than the delete may be of another
    type. The runs go only by the last delete that removed a procedure (`_retire_followers`).
    One whose trace names the version a memory.delete_version checked retires only the
    chunks of the removed value, as that op does, so another row's value of the key keeps
    its own. A copy's head older than the checked version is not that value: a backup that
    copied loom.memory before the version was written and the chunk table after holds its
    chunks, which the head's passages do not name, so those of the key no live head of the
    copy writes, created by `before`, go too (`retire_unheaded_chunks`). A memory.delete
    retired every chunk of its user's key, which a head of a type that writes none does
    not reach: its carry retires them so too, an earlier one's by its time under a later
    memory.delete_version. The chunk rule is that of the deletes the trace names
    (`restore_carry_chunks`), a later clear's none. A key only clears and sweeps removed
    (`cleared`) keeps all but its search rows below the version, as `memory.clear` leaves
    them (`bulk_tombstone_scope`): a procedure's runs are the key's, another writer's too.
    A blacklist sweep retires a kind's records beside them (`tombstone_cascade_by_ids`),
    which `swept` names, each below the last sweep that did, whoever removed the key."""
    import server.memory.store as memory_repo
    from server.memory.domain.delete_marks import (
        restore_carry_chunks,
        restore_carry_copied,
        restore_carry_delete,
    )
    from server.memory.store.rows import identity_key

    carried = restore_carry_delete(trace)
    if cleared:
        ts = datetime.now(UTC).replace(tzinfo=None)
        below = version if carried is None else carried[0]
        await memory_repo.tombstone_embeddings_for_key(
            *identity_key(row), ts=ts, version=below, ch=get_client()
        )
        for schema, bound in sorted(_schema_bounds(swept or {}).items()):
            await _retire_records(row, schema=schema, version=bound, carried=(below, before))
        return
    # The chunks go as the deletes retired them, which the trace names: a later clear
    # retired none.
    rule = restore_carry_chunks(trace)
    checked = None if carried is None else carried[1]
    if rule is not None:
        checked = rule.checked
    op = "memory.delete_version" if checked is not None else "memory.delete"
    await _retire_derived(
        row,
        version=version,
        op=op,
        only_its_chunks=checked is not None,
        strict=True,
        carried=None if carried is None else (carried[0], before),
        types=types,
        own_type=own_type,
        summaries=summaries,
        swept=swept,
    )
    key = identity_key(row)
    copied = restore_carry_copied(trace)
    if copied is not None and (checked is None or copied < checked):
        await retire_unheaded_chunks(key, before=before, checked=checked is not None, apply=True)
    if checked is not None and rule is not None and rule.whole_by is not None:
        # An earlier memory.delete retired every chunk of the key then.
        await retire_unheaded_chunks(key, before=rule.whole_by, checked=False, apply=True)


async def _tombstone_removals(
    removals: Sequence[tuple[Any, Pair[Any], bool, list[Any]]],
    *,
    only_its_chunks: bool,
    unserved_gone: bool,
) -> list[tuple[int, int, int]]:
    """Tombstone each of `removals` (its row, its key's pair, whether it is a kept version,
    and the versions under the other name that go with it) in turn (`_tombstone_key`), and
    return each one's version and counts. A refusal or a refused record met once an earlier
    row went (the caller's own kept row's, after the served version) answers
    `_partly_removed`."""
    done: list[tuple[int, int, int]] = []
    for row, row_pair, kept, others in removals:
        try:
            done.append(
                await _tombstone_key(
                    row,
                    others,
                    row_pair,
                    only_its_chunks=only_its_chunks,
                    kept=kept,
                    unserved_gone=unserved_gone,
                )
            )
        except Exception as e:
            if done and _says_nothing_changed(e):  # the served version went; the kept row stays
                raise _partly_removed() from e
            raise
    return done


async def _removable(existing: Any, pair: Pair[Any], *, kept: bool) -> list[Any]:
    """The versions of `existing`'s key under the other name (`pair`) that a delete of it
    removes with it, once every refusal of the delete is raised: a lock, a row that is not
    the caller's, a memory only a person may delete. Every other version stays when
    `existing` is a `kept` one. No refusal or rule read judges a version the caller is not
    served here: it goes with `existing` as private work, where one only a person may
    delete stays, unnamed (`_retire_other_names`)."""
    _lock.assert_unlocked(existing, "delete", op="memory.delete")
    assert_own_row(existing, op="memory.delete")
    # Before the removal's record: replayed, it would delete a row this call may not.
    # A delete of a kept version removes that one alone: the shared version stays for
    # every other reader.
    others = list(pair.others(existing.namespace, kept=kept))
    served = pair.admitted(others)
    await protection_gate.refuse_early([existing, *served], "delete")
    return [*await protection_gate.left_to(served, "delete"), *pair.hidden_of(others)]


async def _tombstone_key(
    existing: Any,
    others: Sequence[Any],
    pair: Pair[Any],
    *,
    only_its_chunks: bool,
    kept: bool,
    unserved_gone: bool,
) -> tuple[int, int, int]:
    """Tombstone `existing` and `others` (`_removable`) inside the key's governance removal:
    the tombstone's version, and the summaries citing the key it retired and downgraded.
    A person's `kept` version takes only its own vectors and chunks while its key stays
    live. With `unserved_gone`, versions of the key the caller is not served went just
    before and left the summaries to this removal (`_delete_unserved`), which judges each
    once: every one when no version of the key stays, and otherwise, or when the removal
    raises, those the caller is not served, as private work."""
    # The version is drawn here, right before the insert: the vector retire skips rows at
    # or above it, so the later it is drawn the fewer late vector writes it leaves live.
    version = version_over(existing)
    try:
        # The record names this version; one of `others` with another id is named by a
        # record of its own, written only when its tombstone goes (`_retire_other_names`).
        async with _removal("memory.delete", existing, {"ids": [str(existing.memory_id)]}):
            with _no_record_unless_sent():
                await _write_tombstone_row(existing, version=version, refuse_value=True)
            # A kept version deleted beside a live version of its key leaves the key's own
            # state, its run ledger, its record and the summaries built from it, to that one.
            key_live = kept and await _key_still_live(existing)
            try:
                await _retire_followers(
                    existing,
                    version=version,
                    op="memory.delete",
                    only_its_chunks=only_its_chunks,
                    key_live=key_live,
                )
            finally:
                # The tombstone is in: a retry finds no live row and returns found=False, so
                # the event is recorded whatever fails while retiring what was derived from it.
                if await webhooks.announce(
                    [("memory.tombstoned", memory_change(existing, version))]
                ):
                    note_webhook_shape()
            # A kept delete removes nothing else (`others` is empty).
            tombstoned = downgraded = 0
            if not key_live:
                tombstoned, downgraded = await _retire_other_names(existing, others, pair)
            elif unserved_gone:
                # Those the caller reads stay, as the unserved versions' own removal leaves them.
                await _judge_unserved_apart(existing)
    except Exception:
        if unserved_gone:
            # A retry finds no unserved version, so the summaries they left are judged here.
            await _judge_unserved_apart(existing)
        raise
    return version, tombstoned, downgraded


async def _key_still_live(existing: Any) -> bool:
    """Whether the key of `existing`, a kept version just tombstoned, still has a live
    version under its target or the target's shadow, whoever it is stored under: the
    shared one every other reader reads. A failed read answers that it has, so nothing
    the key still rests on is retired on a guess."""
    import server.memory.store as memory_repo

    try:
        live = await memory_repo.live_source_keys(
            existing.org, existing.namespace, [existing.memory_key]
        )
    except Exception as e:  # noqa: BLE001 — the tombstone stands; the key's state stays
        log.warning(
            "memory.delete: key liveness of %s unread: %s", existing.memory_key, error_summary(e)
        )
        return True
    return bool(live)


async def _retire_other_names(
    existing: Any, others: Sequence[Any], pair: Pair[Any]
) -> tuple[int, int]:
    """Tombstone `others`, the versions of the key's `pair` under the other name than the
    deleted `existing` that go with it: those the caller is served, then those it is not,
    as private work (`_delete_unserved`), inside the removal of `existing`; then judge the
    summaries that cite the key by what stays. One whose id the removal of `existing` does
    not name goes in a removal of its own, filed as that one is, whose record goes only
    with its tombstone. A failure over a served version raises once the rest is done:
    reads would serve it next."""
    named = str(existing.memory_id)

    def removal(row: Any) -> AbstractAsyncContextManager[Any] | None:
        rid = str(row.memory_id)
        return None if rid == named else _removal("memory.delete", existing, {"ids": [rid]})

    left: Exception | None = None
    if served := pair.admitted(others):
        try:
            await tombstone_unannounced(
                served,
                trace=DELETED_LABEL_TRACE,
                op="memory.delete",
                key_retired={existing.memory_type},
                recorded=removal,
            )
        except Exception as e:  # noqa: BLE001 — the summaries are judged whatever stays
            left = e
    await _delete_unserved(pair.hidden_of(others), existing, judge=False, beside=True)
    counts = await _retire_summaries(
        existing, op="memory.delete", served=await _admits(existing.org, existing.namespace)
    )
    if left is not None:
        # Reads now serve that version: the caller deletes again. `existing` went, so the
        # answer is not that version's refusal or refused record, which says nothing
        # changed.
        if _says_nothing_changed(left):
            raise _partly_removed() from left
        raise left
    return counts


# What a failure judging the summaries of versions a delete's caller is not served logs
# where the request's diagnostics withhold lines (`diagnostics.log_apart`).
_SUMMARIES_UNJUDGED_WITHHELD = "summaries of versions a request is not served were left unjudged"


async def _delete_unserved(
    rows: Sequence[Any], asked: Any, *, judge: bool = True, beside: bool = False
) -> bool:
    """`_delete_each_unserved` of `rows` on the request and before the answer, as private
    work (`labels.remove_unserved`), so the delete sends and counts what it does over none
    of them: whether a version went. A failure leaves what did not go, for the key's next
    delete or keyed write, and is logged for the operator from no request with how many
    rows stay; the answer is the one over none of them, which an error would tell apart."""
    gone: list[Any] = []
    await labels.remove_unserved(
        "memory.delete",
        len(rows),
        functools.partial(_delete_each_unserved, rows, asked, gone, judge=judge, beside=beside),
        left=lambda: f"{len(rows) - len(gone)} row(s) the request is not served stay",
    )
    return bool(gone)


async def _delete_each_unserved(
    rows: Sequence[Any], asked: Any, gone: list[Any], *, judge: bool, beside: bool
) -> None:
    """Delete `rows`, the live versions of a key the caller is not served, inside the key's
    governance removal, filed under `asked` (the identity the key was looked up under, or
    with `beside` the version served beside them), so a restore takes them out again, each
    that went appended to `gone`: for a delete that answers as for a missing key, for one
    served a version beside them, and, without `judge`, for one that tombstones the caller's
    own kept row of the key next, the user named holding no row the caller is served. With
    `judge` the summaries that cite the key and that the caller reads are left as they are,
    so nothing the caller reads says the versions existed, and the rest are judged here.
    Without it none is: the removal they go with judges them (`_tombstone_key`). Each
    version goes in a removal of its own, whose record names it alone and goes only with its
    tombstone, so a version whose tombstone is refused is named by no record; one with the
    id of the version served `beside` them goes in that one's removal, whose record names
    it, and the run ledger and record of that one's type went with it. When a record cannot
    be written its version and those after it stay, and when a write fails what it did not
    remove stays; those that went before are judged as above all the same, and the failure
    is raised. A failure judging the summaries is logged for the operator from no request
    as summaries left unjudged, whatever went: no row stays for it. A version only a person
    may delete stays, and no record names it."""
    named = str(asked.memory_id) if beside else ""

    def removal(row: Any) -> AbstractAsyncContextManager[Any] | None:
        rid = str(row.memory_id)
        return None if rid == named else _removal("memory.delete", asked, {"ids": [rid]})

    rows = await protection_gate.left_to(rows, "delete")
    if not rows:
        return
    left: Exception | None = None
    try:
        await tombstone_unannounced(
            rows,
            trace=DELETED_LABEL_TRACE,
            op="memory.delete",
            key_retired={asked.memory_type} if beside else (),
            recorded=removal,
            gone=gone,
        )
    except Exception as e:  # noqa: BLE001 — what went is judged whatever stays
        left = e
    # What went is judged, every version or those before a failure, on the path of the
    # versions' records, as quorum writes. A cancel is not caught and goes on unjudged, so
    # the delete stops where it was cancelled.
    if gone and judge:
        try:
            with governance_journal.journalled_by("memory.delete"):
                await _judge_unserved_summaries(gone[0])
        except Exception as e:  # noqa: BLE001 — the versions went; a held error goes on
            log_apart(
                log,
                logging.WARNING,
                _SUMMARIES_UNJUDGED_WITHHELD,
                "memory.delete: summaries of versions the caller is not served unjudged: %s",
                error_summary(e),
            )
    if left is not None:
        raise left


async def _judge_unserved_apart(row: Any) -> None:
    """`_judge_unserved_summaries` of `row`'s key, once versions the caller is not served
    went, as private work on the request (`labels.remove_unserved`): a failure is logged
    from no request as summaries left unjudged."""
    await labels.remove_unserved(
        "memory.delete",
        1,
        functools.partial(_judge_unserved_summaries, row),
        left="summaries of versions the caller is not served unjudged",
        withheld=_SUMMARIES_UNJUDGED_WITHHELD,
    )


async def _judge_unserved_summaries(row: Any) -> None:
    """Judge the summaries that cite `row`'s key as `_retire_summaries` does, leaving those
    the caller reads as they are (`leave_served`). A failure raises, for its caller to log
    from no request as summaries left unjudged."""
    import server.memory.store as memory_repo

    await memory_repo.downgrade_consolidated_dependents(
        row.org,
        row.namespace,
        row.memory_key,
        ch=get_client(),
        served=await _admits(row.org, row.namespace),
        leave_served=True,
    )


async def delete_unread_row(row: Any) -> bool:
    """Delete `row`, a live version that reads for nobody, for a caller its op admitted
    (`items_gone.handle_delete_unreadable`): inside its key's governance removal on
    `memory.delete`'s path, filed under the row's own identity, a tombstone that keeps the
    row's label (`_write_tombstone_row`, over the head read). Nothing of its content is
    read or answered and no webhook announces it. No value is refused, unlike
    `memory.delete`: the row goes because nobody can read it, not because its writer took
    its content back, and a refusal would keep that content out of every later write of
    the writer's scope. The tombstone is noted, so the op's audit row, which names the
    row's id, takes the row's label and is served only to the readers the row is
    (`audit_label`). While another version of its key
    stays live, the row's own vectors and chunks go and the key's ledger, record and
    summaries stay; else they go too, the summaries the caller reads left as they are. The
    check that picks those serves no row, so it marks no mirror read
    (`per_item_scope.checking_rows`). A version only a person may delete is refused 423
    before anything is written. A lock on the row does not refuse it, unlike
    `memory.delete`: `memory.unlock` reads the row by its key, and a row that reads for
    nobody is read by no caller, so its lock would keep it forever. Whether the tombstone
    was written: false when the head moved since it was read."""
    await protection_gate.refuse_early([row], "delete")
    version = version_over(row)
    async with _removal("memory.delete", row, {"ids": [str(row.memory_id)]}):
        try:
            with _no_record_unless_sent():
                await _write_tombstone_row(
                    row, version=version, trace=DELETED_LABEL_TRACE, exact=True
                )
        except AdmissionContendedError:
            return False
        key_live = await _key_still_live(row)
        await _retire_followers(row, version=version, op="memory.delete", key_live=key_live)
        if not key_live:
            # The answer is `deleted` alone, so nothing the check admits reaches it.
            with per_item_scope.checking_rows(serves=False):
                served = await _admits(row.org, row.namespace)
            await _retire_summaries(row, op="memory.delete", served=served, leave_served=True)
    return True


async def _own_kept_row(
    identity: Any,
    memory_key: str,
    own_kept: OwnKept,
    *,
    strong: bool,
    include_expired: bool = True,
) -> MemoryRow | None:
    """The caller's own row of `memory_key` under `identity`'s agent and session (any
    agent under the wildcard agent) that a write kept for its person (`own_kept`), filed
    under the person's user rather than the one `identity` names: what memory.get serves
    when the user it names holds no row of the key (`_point_lookup`), and what
    memory.delete deletes with that user's row. It is read alone (`get_by_key`'s
    `own_kept_only`), so a row of that user never hides it. None when the request reads no
    label set of the namespace's derived shadow that holds the person's kept entry
    (`own_kept_read`), and when there is no such row."""
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    with traced("ch.query.memory", op="point_lookup_kept", memory_key=memory_key):
        row = await memory_repo.get_by_key(
            identity,
            memory_key,
            fresh=True,
            strong=strong,
            include_expired=include_expired,
            scope=request_scope(),
            own_kept=own_kept,
            own_kept_only=True,
        )
    own = (
        row is not None
        and not same_user(row, identity)
        and naming.is_shadow(row.namespace)
        and row.actor == own_kept.actor
        and label_scope.kept_entry(own_kept.person) in row.input_namespaces
    )
    return row if own else None


def _identity_of(row: Any) -> Any:
    """The identity tuple of `row`, under the namespace the request names (its target)."""
    import server.memory.store as memory_repo

    return memory_repo.Identity(
        org=row.org,
        namespace=naming.target_of(row.namespace),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
    )


def _distinct_heads(rows: Sequence[Any]) -> list[Any]:
    """`rows` without a second read of the same head (one name and identity)."""
    seen: dict[tuple[str, str, str, str], Any] = {}
    for r in rows:
        seen.setdefault((r.namespace, r.agent, r.user_id, r.session_id), r)
    return list(seen.values())


async def _admits(org: str, namespace: str) -> Callable[..., bool]:
    """The request's label condition of `namespace`'s target, as a test of one stored row
    (`label_scope.admits`, whose keywords it takes)."""
    scope = await label_scope.scope(org, [naming.target_of(namespace)])
    return functools.partial(label_scope.admits, scope=scope)


async def tombstone_unannounced(
    rows: Sequence[Any],
    *,
    trace: str,
    op: str,
    superseded: bool = False,
    key_retired: Collection[str] = (),
    recorded: Callable[[Any], AbstractAsyncContextManager[Any] | None] | None = None,
    gone: list[Any] | None = None,
) -> list[Any]:
    """Tombstone each of `rows`, live versions of a key that a keyed write or delete leaves
    behind (those under the other name than the row it stored or deleted, or those the
    caller is not served), `trace` as their source_trace. A `superseded` version, one a
    keyed write revised under the other name, takes only its vectors and chunks
    (`_retire_searched`): the key lives on, so its procedure's run ledger, its kind's
    record and the summaries that cite it stay. A deleted one takes its run ledger and
    kind record too (`_retire_followers`). Those are the key's, so they go once for each
    memory type, and not for a type in `key_retired`, whose went with the version a
    delete served. The delete judges the summaries that cite the key once every version
    of it is gone (`_retire_summaries`). No webhook or value refusal goes with them, on
    ClickHouse no audit row, and no audit row of the request takes their labels
    (`audit_label.unnoted`), so the caller learns nothing of a version it could not
    read. Each is drawn over the version read: one that moved since stays, and reads
    resolve the two names by the served version. `recorded`, for a delete: a row's own
    governance removal (None when another removal of the delete names it already), around
    its tombstone and what retires with it, so its record goes only when the tombstone
    does and names no version that stayed. Returns the rows tombstoned; `gone`, when
    given, is the list they are appended to, so a caller still holds those that went when
    a later one raises."""
    done = gone if gone is not None else []
    retired = set(key_retired)
    for row in rows:
        version = version_over(row)
        removal = recorded(row) if recorded is not None else None
        # No audit row of the request names a version left behind, so none takes its label:
        # a caller's own row of a plain key is listed as with no such version.
        with audit_label.unnoted():
            async with removal if removal is not None else nullcontext():
                try:
                    with _no_record_unless_sent() if removal is not None else nullcontext():
                        await _write_tombstone_row(row, version=version, trace=trace, exact=True)
                except AdmissionContendedError:
                    continue
                done.append(row)
                if superseded or row.memory_type in retired:
                    await _retire_searched(row, version=version, op=op)
                else:
                    retired.add(row.memory_type)
                    await _retire_followers(row, version=version, op=op)
    if done:
        log.debug("label pair: %d version(s) tombstoned unannounced", len(done))
    return done


async def handle_memory_delete_version(
    input: MemoryDeleteVersionInput,
) -> MemoryDeleteVersionOutput:
    """Tombstone one version of a key under this exact identity, or nothing when the row
    under it has moved on. Conditional writes of the key wait for the key lock (under
    Postgres, those of this process; the commit's head recheck orders another replica's). A
    plain write takes none: one that committed after the version check is put back above the
    tombstone here, and one still in flight lands above it: on ClickHouse it lifts itself
    (`write_fence`); under Postgres a tombstone it did not read refuses its commit and it
    starts over above it (`pg_memory.write_recheck`), and the check reads the key's history
    once ClickHouse holds every row of the key committed (`_history_in_clickhouse`).
    Either way the write after the named version stays.

    `withdraw_version` writes the same tombstone, check and removal record and records no
    refusal of the removed text. It answers 503 `rollout_incomplete` until every live
    replica reads a check's choice (`WITHDRAWAL_MIGRATION`); a delete never waits."""
    import server.memory.store as memory_repo

    if input.agent == "*":
        raise ValidationError("memory.delete_version needs a concrete agent, not '*'")
    # Cached: a caller withdrawing many copies sends one call per row. A replica a release
    # behind does not read a check's choice, so its recovery of this withdrawal's check
    # would record a refusal, which nothing lifts.
    if input.withdraw_version:
        await machines.require_fleet_cached(WITHDRAWAL_MIGRATION)
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    try:
        async with key_write_lock.key_write_locks.hold(
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            input.session_id,
            input.memory_key,
        ):
            return await _delete_version_locked(input, identity)
    except _DeleteDeferred:
        # Written once the key lock is released: the insert may wait out the same outage.
        await _audit_deferred(input)
        raise


async def _retry_owed_check(input: MemoryDeleteVersionInput) -> MemoryDeleteVersionOutput:
    """The answer of a call that finds no head it is served, under the key lock: a retry of
    a delete of this version whose check is owed (it answered 503) runs the check now and
    answers as the delete would have; any other call answers `found=false`, as for no
    check."""
    import server.memory.store as memory_repo

    # What this reads and sends depends on a check of a version the caller may not be
    # served, as the call's read of the key's head depends on a head it may not be served,
    # so its store figures are held back whatever it finds.
    request_work.withhold_store_parts()
    # The lookup names this call's choice. A check of the other choice is another
    # removal's, left to its own retry or the worker: until it has run, this call
    # answers as a read of the key does, which finds no row. So a caller that asked
    # for a refusal is never told its text is refused when the open check records none.
    # The version may be stored under the namespace or its derived shadow, and its
    # check is filed under that name. Both names are looked up whatever the first
    # holds, so the statements sent and a failure of either do not depend on where a
    # check the caller may not be served is filed.
    find = pg_delete_checks.find_open if pg.enabled() else memory_repo.find_delete_check
    found = []
    for name in naming.key_names(input.namespace):
        ident = (input.org, name, input.agent, input.user_id, input.session_id)
        found.append(
            await find(
                *ident,
                input.memory_key,
                checked=int(input.version),
                refuse_value=not input.withdraw_version,
            )
        )
    check = next((c for c in found if c is not None), None)
    if check is not None and not check["done"]:
        try:
            answer = await rerun_delete_check(check, as_caller=True)
        except Exception as e:  # served the version: the worker finishes the check
            raise _check_deferred(e) from e
        if answer is not None:
            return answer
    return MemoryDeleteVersionOutput(tombstoned=False, found=False)


async def _delete_version_locked(
    input: MemoryDeleteVersionInput, identity: Identity
) -> MemoryDeleteVersionOutput:
    """`handle_memory_delete_version` under the key lock."""
    import server.memory.store as memory_repo

    existing = await memory_repo.get_by_key(
        identity, input.memory_key, fresh=True, strong=True, scope=request_scope()
    )
    if existing is None:
        return await _retry_owed_check(input)
    # The call's audit row, a deferred one too, names the row it acts on to its readers.
    audit_label.note(existing)
    if existing.version != input.version:
        return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
    _lock.assert_unlocked(existing, "delete", op="memory.delete_version")
    assert_own_row(existing, op="memory.delete_version")
    await protection_gate.refuse_early([existing], "delete")  # as handle_memory_delete does
    version = version_over(existing)
    # The check this delete owes after its tombstone, recorded with it: when the check
    # cannot run now, a retry or the delete_version_check worker runs it, so a write it
    # would have found is never left under the tombstone. On ClickHouse its row goes
    # inside the tombstone's write fence, after the removal's record and before the
    # tombstone, so a refused tombstone owes none and a retry or the worker always runs
    # it under a record (`_write_tombstone_row`). A row whose insert failed leaves nothing
    # to run, but one that timed out can still commit: it answers the same 503, and a
    # retry or the worker finishes that delete. Under Postgres the tombstone's commit
    # inserts the check's job, so both land or neither does. The check holds the
    # caller's choice, which a tombstone its recovery writes reads.
    check: dict[str, Any] = {
        "org": existing.org,
        "namespace": existing.namespace,
        "agent": existing.agent,
        "user_id": existing.user_id,
        "session_id": existing.session_id,
        "memory_key": existing.memory_key,
        "checked": int(input.version),
        "tombstone": version,
        "checked_state_sha256": checked_state_sha256(existing),
        "refuse_value": not input.withdraw_version,
    }
    body: dict[str, Any] = {"ids": [existing.memory_id], "version": int(input.version)}
    if input.withdraw_version:
        body["withdrawn"] = True  # the record says the removal refused no text
    # The recovery and the check run inside the removal too: a tombstone the recovery
    # writes commits the record, and what the check retires goes as quorum writes.
    async with _removal("memory.delete_version", existing, body):
        # The tombstone, and a reconciliation after it, record first: whatever stops
        # either before a tombstone was sent leaves no record.
        with _no_record_unless_sent():
            try:
                # `exact`: a withdrawal takes no forget fence, so the head compare under
                # the key fence is asked for by name, not left to follow from the refusal.
                await _write_tombstone_row(
                    existing,
                    version=version,
                    trace=_own_trace(check),
                    refuse_value=check["refuse_value"],
                    exact=True,
                    owed=check,
                )
            except (AdmissionContendedError, AuthInsufficientError):
                # The tombstone was refused before it was sent over a head that moved
                # since the read: the head compare, or the review check over a pending
                # proposal that replaced it (a tombstone carries no content a rule
                # refuses). Reconcile the newer head rather than treat it as an
                # uncertain insert. The refusal came before the record and the check
                # (under Postgres the refused commit took both with it), so a tombstone
                # written now writes them.
                try:
                    answer = await rerun_delete_check(check, owes_check=True)
                except _RefusedBeforeSend as e:  # before any tombstone of the call went
                    raise e.refusal from e.refusal.__cause__
                except Exception as e:
                    # The worker finishes it once its check is recorded, or a retry while
                    # the version is live. A refusal too: one met while reconciling may
                    # follow its tombstone (a copy-back's commit).
                    raise _check_deferred(e) from e
                if answer is None or not answer.tombstoned:
                    governance_journal.removed_nothing()  # the key moved on, or was erased
                return answer or MemoryDeleteVersionOutput(tombstoned=False, found=False)
            except _RefusedBeforeSend as e:
                # No tombstone was sent, none is owed; the record may stand.
                raise e.refusal from e.refusal.__cause__
            except Exception as e:  # the worker finishes a recorded check, a retry a live version
                if _says_nothing_changed(e):
                    # The tombstone's record was refused, or its checks refused it (a
                    # protection placed since the call's own check), in its write fence or
                    # its Postgres commit: nothing was sent and nothing is owed, so the
                    # refusal is the answer.
                    raise
                raise _check_deferred(e) from e
        try:
            try:
                return await finish_delete_check(existing, check)
            except AdmissionContendedError:
                # A write since refused the check's copy-back: the check runs once more.
                return await finish_delete_check(existing, check)
        except Exception as e:  # a retry or the worker finishes the recorded check
            raise _check_deferred(e) from e


async def _audit_deferred(input: MemoryDeleteVersionInput) -> None:
    """The op's audit row for a call that answers the deferred 503. The transport writes one
    only for a call that succeeds, and the delete may stand once a retry or the worker runs
    its check: the row names the call as the transport would, its outcome `deferred`. The
    worker that finishes it writes none; a retry is its own call with its own row. Best
    effort, as every audit row is (it goes to the ClickHouse that just failed). Never
    raises."""
    from server.core.logging_config import request_id_var
    from server.observability import audit

    await audit.emit(
        "memory.delete_version",
        org=input.org,
        namespace=input.namespace,
        actor=caller_in(input.org) or "anonymous",
        subject={**audit.input_subject(input), "outcome": "deferred"},
        request_id=request_id_var.get() or "",
    )


class _DeleteDeferred(BackendUnavailableError):
    """The 503 of a delete that did not finish (`_check_deferred`)."""


def _check_deferred(e: Exception) -> _DeleteDeferred:
    """The 503 of a delete that did not finish: its check record, its tombstone or the check
    after it failed, or a retry's run of an owed check failed once the caller was known to
    be served the removed version. The delete may stand, and a recorded check stays owed
    to the worker, which finishes it; a version still live is deleted by a retry."""
    degradations.partial("memory.delete_version", "check_deferred", e)
    log.warning("memory.delete_version: the delete did not finish: %s", e)
    return _DeleteDeferred(
        "the delete did not finish and may already stand; the background worker finishes "
        "its recorded check, and a retry deletes a version that is still live"
    )


async def finish_delete_check(
    existing: Any,
    check: dict[str, Any],
    *,
    tombstone: int | None = None,
    deadline: float | None = None,
) -> MemoryDeleteVersionOutput:
    """The check memory.delete_version owes after its tombstone (the recorded one, or
    `tombstone` when recovery wrote it again), and its answer: when the key moved on
    (`_key_moved_on`) nothing derived is retired; otherwise the delete stands and what
    `existing` (the removed version) derived retires. The recorded check is then marked
    done. A retry and the delete_version_check worker run it again for a delete whose own
    run failed or was not marked done; a run under a narrower read scope than an earlier one
    (the worker's) retires again a chunk that run put back for a row outside it. `deadline`
    bounds the wait for ClickHouse (`_history_in_clickhouse`)."""
    checked = int(check["checked"])
    tombstone = int(check["tombstone"]) if tombstone is None else tombstone
    # Not for the delete's own tombstone: `_after_checked` sets it aside, and one whose
    # flush went unanswered stays owed under its writer's lease past this wait's budget.
    await _history_in_clickhouse(existing, except_version=tombstone, deadline=deadline)
    moved_on = await _key_moved_on(
        existing, checked=checked, tombstone=tombstone, withdrawn=not refuses(check)
    )
    if moved_on is not None:
        answer = moved_on
    else:
        # The reply counts the summaries the caller reads, as memory.delete's does.
        tombstoned, downgraded = await _retire_derived(
            existing,
            version=tombstone,
            op="memory.delete_version",
            only_its_chunks=True,
            served=await _admits(existing.org, existing.namespace),
        )
        answer = MemoryDeleteVersionOutput(
            tombstoned=True,
            version=tombstone,
            dependents_tombstoned=tombstoned,
            dependents_downgraded=downgraded,
        )
        # Here, where every finish of the delete passes (the call itself, a retry of
        # a deferred one, the delete_version_check worker).
        if await webhooks.announce([("memory.tombstoned", memory_change(existing, tombstone))]):
            note_webhook_shape()
    try:
        await _close_check(check)
    except Exception as e:  # noqa: BLE001 — a check left open runs again
        log.warning("memory.delete_version: the check ran but was not marked done: %s", e)
    return answer


async def rerun_delete_check(
    check: dict[str, Any],
    *,
    deadline: float | None = None,
    owes_check: bool = False,
    as_caller: bool = False,
) -> MemoryDeleteVersionOutput | None:
    """Run an owed check (the caller holds the key lock) and answer as its delete would
    have, or close it and answer None when the removed version was erased since. When the
    tombstone is missing from the key's history (its insert failed), the check runs against
    another tombstone of this same delete (a retry's), or writes one when nothing came
    after the removed version, at a new version so the namespace's watermark moves, or
    otherwise answers how the key moved on. An insert that timed out can still commit: it
    lands aimed at the same version and counts as this same delete (`_key_moved_on`). A
    tombstone the other choice wrote over that version, a withdrawal's for a delete or a
    delete's for a withdrawal, is never this check's (`_own_trace`, `_after_checked`).
    `deadline` bounds the waits for ClickHouse (`_history_in_clickhouse`). `owes_check`:
    neither the check's job nor its row exists (its delete's tombstone was refused), so a
    tombstone written here writes it, after the removal's record; a retry and the worker
    run a check that exists.

    `as_caller`: a retry's run, for a caller who may not be served the removed version
    (`_caller_served`). One it is not served answers None, as an erased one does, and
    leaves the check owed to the worker; one it is served is noted for the call's audit
    rows, as the delete's own call notes it. Until the caller is known to be served it, a
    failure answers None too and leaves the check owed (the wait for ClickHouse, the
    history read, the close of an erased version's check, the scope's load), for a served
    caller as well: a 503 there would tell a check the caller is not served from none."""
    if not as_caller:
        owed = await _owed_versions(check, deadline=deadline)
    else:
        try:
            owed = await _owed_versions(check, deadline=deadline, as_caller=True)
        except Exception as e:  # noqa: BLE001 — must not tell a hidden check from none
            # For operators, the error's type alone: the line names no key, version or row.
            log.info(
                "memory.delete_version: a retry left a check to the worker: %s", type(e).__name__
            )
            return None
    if owed is None:
        return None
    removed, committed = owed
    checked, tombstone = int(check["checked"]), int(check["tombstone"])
    own = _own_trace(check)
    # A retry and the worker run the check outside the delete's own block, whose removal its
    # first call recorded: the tombstone the check writes again, the copy it writes back,
    # what it retires and its done row go on that removal's path, as quorum writes.
    with governance_journal.journalled_by("memory.delete_version"):
        if committed is None:
            recovered = await _recover_missing_tombstone(
                removed, check, tombstone, owes_check=owes_check
            )
            if isinstance(recovered, MemoryDeleteVersionOutput):
                return recovered
            tombstone = recovered
            if tombstone != int(check["tombstone"]):
                committed = await _version_row(removed, tombstone)
                if committed.tombstoned_at is None or committed.source_trace != own:
                    raise BackendUnavailableError(
                        "the recovered tombstone no longer matches its check"
                    )
                removed = committed.model_copy(update={"version": checked, "tombstoned_at": None})
        return await finish_delete_check(removed, check, tombstone=tombstone, deadline=deadline)


async def _owed_versions(
    check: dict[str, Any], *, deadline: float | None, as_caller: bool = False
) -> tuple[Any, Any] | None:
    """The version `check` removed and its own committed tombstone (None when the key's
    history misses it), read once ClickHouse holds the key's rows; None, with the check
    closed, when the removed version was erased since. With `as_caller`, None as well when
    the caller is not served the removed version (`_caller_served`), the check left owed;
    one it is served is noted for the call's audit rows."""
    import server.memory.store as memory_repo

    checked, tombstone = int(check["checked"]), int(check["tombstone"])
    ident = (check["agent"], check["user_id"], check["session_id"])
    # Before the first history read: the removed version or the tombstone may still be
    # unpublished, and either one missing would close the check or misread it.
    await _history_in_clickhouse(check, deadline=deadline)
    rows = await memory_repo.fetch_version_rows(
        check["org"],
        check["namespace"],
        [(check["memory_key"], checked), (check["memory_key"], tombstone)],
        sequential=True,
    )
    mine = {r.version: r for r in rows if (r.agent, r.user_id, r.session_id) == ident}
    removed = mine.get(checked)
    committed = mine.get(tombstone)
    own = _own_trace(check)
    if committed is not None and (committed.tombstoned_at is None or committed.source_trace != own):
        committed = None
    if committed is not None:
        # History can lose the checked state to a same-version collision. The
        # committed tombstone carries the content this deletion actually removed.
        removed = committed.model_copy(update={"version": checked, "tombstoned_at": None})
    if removed is None:
        # On the removal's path, as the rest of the check (`rerun_delete_check`).
        with governance_journal.journalled_by("memory.delete_version"):
            await _close_check(check)
        return None
    if as_caller:
        if not await _caller_served(removed):
            return None
        audit_label.note(removed)
    return removed, committed


def _own_trace(check: dict[str, Any]) -> str:
    """The trace of every tombstone the removal of `check` writes: its choice's marker
    over the version it removed. A check without a choice refuses (`refuses`)."""
    return delete_version_trace(check["checked"], withdrawn=not refuses(check))


async def _close_check(check: dict[str, Any]) -> None:
    """Mark `check` done once it has run to its end: ClickHouse-only's `done = 1` row, or
    under Postgres its ready jobs deleted (`pg_delete_checks.close`)."""
    import server.memory.store as memory_repo

    if pg.enabled():
        await pg_delete_checks.close(check)
    else:
        await memory_repo.record_delete_check(check, done=True)


async def _history_in_clickhouse(
    row: Any, *, except_version: int | None = None, deadline: float | None = None
) -> None:
    """Under Postgres, wait until ClickHouse holds every memory row of the key of `row`
    committed so far, so a check reads the key's whole history (`_after_checked`): a write
    answers at its commit, before its publication. Other keys' rows, and the key's rows at
    `except_version`, are not waited for. A wait that runs out (LOOM_PG_PROJECTION_WAIT_MS,
    or at `deadline`, monotonic) raises, and the check stays owed."""
    if pg.enabled():
        await pg_admission.wait_key_published(
            row_field(row, "org"),
            row_field(row, "namespace"),
            key_in_namespace(row),
            except_version=except_version,
            deadline=deadline,
        )


async def _recover_missing_tombstone(
    removed: Any, check: dict[str, Any], tombstone: int, *, owes_check: bool = False
) -> int | MemoryDeleteVersionOutput:
    """Retry known pre-send races; an uncertain send leaves the check owed. The tombstone
    written here refuses the removed text or not as the check's choice says (`refuses`: a
    check without one refuses). `owes_check`: it writes the check's job or row
    (`rerun_delete_check`). A head the caller is not served answers as no head
    (`_strong_head` with `as_caller`), and the answer's `Server-Timing` and ledger row
    name no statement count or bytes read (`request_work.withhold_store_parts`), which
    would tell such a head from no head."""
    for _ in range(4):
        same_delete, others = await _after_checked(
            removed,
            checked=int(check["checked"]),
            tombstone=tombstone,
            withdrawn=not refuses(check),
        )
        if same_delete:
            return max(same_delete)
        if others:
            return tombstone
        expected = check.get("checked_state_sha256", "")
        if not expected or checked_state_sha256(removed) != expected:
            # No write can recover the requested full state from a numeric version.
            # Close this terminal check so it cannot starve newer recovery jobs.
            await _close_check(check)
            return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
        # Whatever the head turns out to be, so withholding is no sign of a hidden one.
        request_work.withhold_store_parts()
        current = await _strong_head(removed, as_caller=True)
        # A same-version collision is invisible to the history's version range.
        if not unchanged(removed, current):
            await _close_check(check)
            if current is None or current.tombstoned_at is not None:
                return MemoryDeleteVersionOutput(tombstoned=False, found=False)
            return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
        try:
            replacement = _above_lift_band(tombstone)
            await _write_tombstone_row(
                removed,
                version=replacement,
                trace=_own_trace(check),
                refuse_value=refuses(check),
                exact=True,
                owed=check if owes_check else None,
            )
            return replacement
        except AdmissionContendedError:
            continue
        except LoomServerError as e:
            if owes_check and _says_nothing_changed(e):
                # The delete's own call, whose first tombstone was refused: this tombstone's
                # checks or its record refused it before its send, and no tombstone of the
                # call has gone, so the call answers this refusal (`_delete_version_locked`).
                raise _RefusedBeforeSend(e) from e
            raise
    raise AdmissionContendedError("the memory kept changing during deletion recovery")


class _RefusedBeforeSend(Exception):
    """A refusal (`refusal`) that memory.delete_version's own call met before any tombstone
    of the call was sent or any check was owed, which the call answers itself rather than
    the deferred 503: an org move's refusal of a tombstone's record, its check row or its
    Postgres commit (`_write_tombstone_row` with `owed`), and a refusal of the tombstone
    its reconciliation writes, by that tombstone's checks (423, 403) or of its record
    (`_recover_missing_tombstone`). The record may stand when a move refused the check
    row. A refusal met later in the reconciliation, once its tombstone may stand, answers
    the 503."""

    def __init__(self, refusal: LoomServerError) -> None:
        super().__init__(str(refusal))
        self.refusal = refusal


async def _key_moved_on(
    existing: Any, *, checked: int, tombstone: int, withdrawn: bool
) -> MemoryDeleteVersionOutput | None:
    """The answer when the key moved on after the version check (`checked`), read with
    sequential consistency; None when it did not. Every tombstone of this same delete (the
    split `_after_checked` makes for its choice, `withdrawn`) is set aside, and the newest
    version left decides. A live row means `version_changed`; another remover's tombstone
    (a delete, a sweep, a dedup, a conflict resolution, or the other choice's removal of
    this version) means it removed the key, not this one (`found=False`). Either one below
    this delete's newest tombstone is written again above it (under Postgres only over
    this delete's own tombstone, `_write_above`), a tombstone stamped as this delete's own
    so the key's head is the row it removed; a head that already carries that row is
    left, and so is the other choice's tombstone, which holds the row this delete names.
    A write still in flight lands above it (`write_fence`, whose module docstring says
    how under each authority). A newest version the caller is not served
    (`_caller_served`) answers `found=False`, as another remover's tombstone does, and is
    written back all the same; neither the copy nor its comparison with this delete's
    tombstone notes its label for the call's audit rows. Every answer here holds its store
    figures back (`request_work.withhold_store_parts`), so its `Server-Timing` and its
    ledger row carry no statement count or bytes read: the two cases behind `found=False`
    send different statements (a tombstone's copy is checked against this delete's own
    first), and holding them back only for a hidden version would itself tell it apart."""
    same_delete, others = await _after_checked(
        existing, checked=checked, tombstone=tombstone, withdrawn=withdrawn
    )
    if not others:
        return None
    request_work.withhold_store_parts()
    row = await _version_row(existing, max(others))
    gone = row.tombstoned_at is not None  # another remover took the key
    hidden = not await _caller_served(row)
    top = max([tombstone, *same_delete])
    # A copy of the other choice's tombstone under this delete's marker would read as a
    # tombstone this delete wrote, with the refusal or without it as this choice says.
    rival = gone and row.source_trace == delete_version_trace(checked, withdrawn=not withdrawn)
    # Of a version the caller is not served, the comparison (`_head_carries` builds both
    # rows) and the copy note no label.
    with audit_label.unnoted() if hidden else nullcontext():
        if not rival and (
            row.version == top
            or (row.version < top and not (gone and await _head_carries(existing, top, row)))
        ):
            # A sweep's marker stays on the sweep's tombstone, which keeps the writes it caught.
            trace = delete_version_trace(checked, withdrawn=withdrawn) if gone else None
            await _write_above(row, tombstone=top, source_trace=trace)
    if gone or hidden:
        return MemoryDeleteVersionOutput(tombstoned=False, found=False)
    return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")


# What a copy of a tombstone does not carry from it: its own version and write stamps, and
# the trace a copy replaces with this delete's marker.
_NOT_CARRIED = frozenset({"version", "updated_at", "tombstoned_at", "source_trace"})


async def _head_carries(existing: Any, top: int, row: Any) -> bool:
    """Version `top` of the key, this delete's newest tombstone, already carries every
    column of `row` a copy would: a copy this delete wrote back, or its own tombstone of
    the row another remover took. Then it is not copied again. What the removing write
    stamped is not the row's: the `tombstoned` status of a by-id tombstone (a sweep, dedup,
    conflict resolution) and a sweep's marker over the row's own reason."""
    import server.memory.store as memory_repo
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX

    head = await _find_version_row(existing, top)
    if head is None:
        return False
    skip = set(_NOT_CARRIED)
    if row.status == "tombstoned":
        skip.add("status")
    if row.expire_reason.startswith(SWEEP_REASON_PREFIX):
        skip.add("expire_reason")
    mine, theirs = (memory_repo.build_memory_version_row(r) for r in (head, row))
    return all(mine[c] == theirs[c] for c in mine if c not in skip)


async def _retire_chunks(
    existing: Any,
    *,
    version: int,
    op: str,
    only_its_own: bool,
    strict: bool,
    before: datetime | None,
) -> None:
    """The memory.set chunks of the key of `existing`, which a tombstone at `version`
    removed, retired (`_retire_searched`). A delete held to one version (`only_its_own`)
    removes that version: a newer value's chunks stay, and it names the chunks as far as
    the key's rows reach, since a higher cap may have written them (`_chunk_reach`)."""
    from server.memory.app import set_chunks as _set_chunks

    ch = get_client()
    reach = await _chunk_reach(existing, op=op, strict=strict) if only_its_own else 0
    if strict:
        await _set_chunks.tombstone_row_chunks(
            existing, ch=ch, only_its_own=only_its_own, before=before, reach=reach
        )
    else:
        await _set_chunks.tombstone_row_chunks_fail_open(
            existing, ch=ch, only_its_own=only_its_own, reach=reach
        )
    if only_its_own:
        await _restore_newer_chunks(
            existing, tombstone=version, op=op, scope=request_scope(), strict=strict, reach=reach
        )


async def _chunk_reach(existing: Any, *, op: str, strict: bool) -> int:
    """How far a plan of the value of `existing` reaches to name every chunk row of the
    key it can hold: 0 when today's cap chunks all of it, else one past the highest index
    of the key's rows a removal reads (`set_chunk_count` of any writer), since a higher
    cap may have written them. Unread, 0, logged, unless `strict`: it raises."""
    import server.memory.store as memory_repo
    from server.memory.app import set_chunks as _set_chunks

    if not _set_chunks.passages_cut(written_value(existing), existing.memory_type):
        return 0
    try:
        return await memory_repo.set_chunk_count(
            existing.org,
            existing.namespace,
            existing.agent,
            str(existing.user_id or "-"),
            existing.memory_key,
            any_writer=True,
        )
    except Exception as e:  # today's cap names the passages
        if strict:
            raise
        log.warning("%s: chunks of %s unread: %s", op, existing.memory_key, error_summary(e))
        return 0


async def _restore_newer_chunks(
    existing: Any,
    *,
    tombstone: int,
    op: str,
    scope: ReadFilters,
    strict: bool = False,
    reach: int = 0,
) -> None:
    """Put back the chunks the removed row `existing` shares with a value search still
    serves: the key's newest value after it, and every other row of the key `scope` may
    read, since a key's memory.set chunk rows are shared by every user, agent and session
    holding it. A chunk row is named by its index and text, so a value keeping a passage at
    the same index shares the row, and its write may land after the delete's check but
    before the retire. On ClickHouse a write inserts its row before its chunks, and this
    read follows the retire, so it sees any write whose chunks it caught; under Postgres a
    first write's row may follow its chunks, so the values are read from the authority's
    heads (`served_key_rows`), the deleter's own newer head included. The values are read
    again after the restore: a delete, or a write the chunks no longer serve, that found
    them retired and left them has them retired again. Each failure is logged and passed,
    unless `strict` (`loom restore-carry`, which fails the entry and finishes the delete on
    its next run, putting them back then): it raises. Each value's passages are named as
    far as `reach`, the key's chunk rows, go.

    Those values are read whatever the caller may read, so a value it is not served keeps
    its chunks; a chunk keeps the label columns of the row that wrote it, and search serves
    it by them. What the restore reads and sends then depends on such a value, so the
    answer's store figures are held back (`request_work.withhold_store_parts`) on every
    restore, not only on one that met a hidden value, which would tell it apart."""
    from server.memory.app import set_chunks as _set_chunks

    removed = _set_chunks.passage_identities(
        written_value(existing), existing.memory_type, at_least=reach
    )
    if not removed:
        return  # a value of no searchable type wrote no chunks
    request_work.withhold_store_parts()
    ch = get_client()
    key_chunks = {
        "org": existing.org,
        "namespace": existing.namespace,
        "memory_key": existing.memory_key,
        "user_id": str(existing.user_id or "-"),
    }
    try:
        shared = removed & await _served_chunks(
            existing, tombstone=tombstone, scope=scope, reach=reach
        )
        if not await _set_chunks.restore_set_chunks(identities=shared, ch=ch, **key_chunks):
            return
    except Exception as e:  # the newer row stands; its chunks only aid search
        if strict:
            raise
        log.warning("%s: shared chunks of %s not restored: %s", op, existing.memory_key, e)
        return
    try:
        stale = shared - await _served_chunks(
            existing, tombstone=tombstone, scope=scope, reach=reach
        )
    except Exception as e:  # unread, the restored chunks retire again
        if strict:
            raise
        log.warning("%s: head of %s unread: %s", op, existing.memory_key, e)
        stale = shared
    if not stale:
        return
    try:
        await _set_chunks.tombstone_set_chunks(only=stale, strong=True, ch=ch, **key_chunks)
    except Exception as e:  # the delete stands; the chunks only aid search
        if strict:
            raise
        log.warning("%s: restored chunks of %s not retired again: %s", op, existing.memory_key, e)


async def _served_chunks(
    existing: Any, *, tombstone: int, scope: ReadFilters, reach: int = 0
) -> frozenset[tuple[int, str]]:
    """The chunk identities search still serves under the key of `existing`: those of its
    own newest value after it (other than the delete's own `tombstone`), and those of every
    other row of the key that `scope` may read and search serves. A row counts when it is
    embedded too (a high row's chunks stay retired). Under Postgres the authority's heads
    hold the own newest value as well (`served_key_rows`), so no history is read. Each
    value's passages are named as far as `reach` goes (`_chunk_reach`)."""
    import server.memory.store as memory_repo
    from server.memory.app import set_chunks as _set_chunks

    served: set[tuple[int, str]] = set()
    # Only rows inside the scope: under a token bounded to one user, whether a chunk comes
    # back must not tell the caller that another user's row holds its passage.
    for r in await memory_repo.served_key_rows(
        existing.org,
        existing.namespace,
        existing.memory_key,
        besides=(existing.agent, existing.user_id, existing.session_id),
        scope=scope,
    ):
        value = memory_repo.parse_memory_value(str(r["value"]))
        served |= _set_chunks.set_chunk_identities(
            value, str(r["memory_type"]), existing.memory_key, at_least=reach
        )
    if pg.enabled():
        return frozenset(served)
    return frozenset(served | await _own_newer_chunks(existing, tombstone=tombstone, reach=reach))


async def _own_newer_chunks(
    existing: Any, *, tombstone: int, reach: int = 0
) -> frozenset[tuple[int, str]]:
    """The chunk identities of the key's newest value after `existing` under its own
    identity (other than the delete's own `tombstone`) when search serves it, as far as
    `reach` goes."""
    from server.memory.app import set_chunks as _set_chunks

    # Either choice's tombstone of the version is the same removal to a chunk read.
    same_delete, others = await _after_checked(
        existing, checked=int(existing.version), tombstone=tombstone, withdrawn=None
    )
    if not others or max(same_delete, default=0) > max(others):
        return frozenset()  # nothing after it, or this delete's own tombstone on top
    newer = await _version_row(existing, max(others))
    if newer.tombstoned_at is not None:
        return frozenset()
    if not is_embedded(newer.memory_type, newer.sensitivity):
        return frozenset()
    return _set_chunks.set_chunk_identities(
        newer.value, newer.memory_type, newer.memory_key, at_least=reach
    )


async def _after_checked(
    existing: Any, *, checked: int, tombstone: int, withdrawn: bool | None
) -> tuple[list[int], list[int]]:
    """The key's committed versions above `checked` under the identity of `existing`, read
    with sequential consistency, other than the delete's own `tombstone`: the other
    tombstones of this same delete (aimed at `checked`: a late or retried insert of it, or a
    copy it wrote back), and the rest. A check reads it after `_history_in_clickhouse`.

    `withdrawn` is the delete's choice, and only that choice's tombstones are its own. One
    the other choice wrote over `checked` is another remover's while none of its own is
    in: a delete then answers `found=False` and never says a withdrawal's tombstone
    refused the text, and a withdrawal never says a delete's refused none. Beside a
    tombstone of its own it is set aside, so each removal stands and retires what the
    version derived. None counts either choice's as the same removal of the version."""
    import server.memory.store as memory_repo

    key = {
        "agent": existing.agent,
        "user_id": existing.user_id,
        "session_id": existing.session_id,
        "memory_key": existing.memory_key,
        "version": checked,
    }
    committed = await memory_repo.versions_above(existing.org, existing.namespace, [key])
    above = committed.get(
        (existing.agent, existing.user_id, existing.session_id, existing.memory_key), []
    )
    own: list[int] = []
    rival: list[int] = []
    others: list[int] = []
    for v, deleted, target, _sha, by_withdrawal in above:
        if not deleted or target != checked:
            others.append(v)
        elif withdrawn is None or by_withdrawal == withdrawn:
            own.append(v)
        else:
            rival.append(v)
    return [v for v in own if v != tombstone], (others if own else others + rival)


async def _find_version_row(existing: Any, version: int) -> Any | None:
    """Version `version` of the key under the identity of `existing`, read with sequential
    consistency; None when it is not committed."""
    import server.memory.store as memory_repo

    ident = (existing.agent, existing.user_id, existing.session_id)
    rows = await memory_repo.fetch_version_rows(
        existing.org, existing.namespace, [(existing.memory_key, version)], sequential=True
    )
    return next((r for r in rows if (r.agent, r.user_id, r.session_id) == ident), None)


async def _version_row(existing: Any, version: int) -> Any:
    """`_find_version_row` for a version a listing just saw committed."""
    row = await _find_version_row(existing, version)
    if row is None:
        raise RuntimeError(f"version {version} of {existing.memory_key!r} was listed, not read")
    return row


def _above_lift_band(tombstone: int) -> int:
    """A version drawn on this process's clock, but above the band the write fence lifts
    writes into over `tombstone` (`write_fence.LIFT_BAND_NS`), so it cannot tie with one
    when another process's clock put the tombstone ahead of this one."""
    from server.memory.app import write_fence

    return max(next_version(), tombstone + write_fence.LIFT_BAND_NS + 1)


async def _write_above(row: Any, *, tombstone: int, source_trace: str | None = None) -> None:
    """`row` written again above `tombstone` (`_above_lift_band`), `source_trace` replacing
    its own when given. Under Postgres a write below the head never becomes the head, so
    `row` is copied only when the head is the tombstone itself, and only over that very
    head: a write landing since refuses the copy (`ADMISSION_CONTENDED`). Only this
    delete's own tombstone lets the copy through, so `_strong_head` is not asked for the
    head as the caller is served it: the head under the name `row` is stored in is read
    whatever the caller may read, and any other head, served or not, leaves the copy
    unwritten."""
    import server.memory.store as memory_repo

    if not pg.enabled():
        copy = _copy_above(row, tombstone, source_trace)
        await insert_memory_versions([copy], ch=get_client())
        # Over this delete's tombstone, as under Postgres `insert_versions_over_heads`
        # hears it: an experiment counts again, a hypothesis is live over no live row.
        await hear_new_rows([copy])
        return
    head = await _strong_head(row)
    if head is None or head.version != tombstone or head.tombstoned_at is None:
        return  # the head is not this delete's tombstone
    back = _copy_above(row, tombstone, source_trace)
    await memory_repo.insert_versions_over_heads([back], [head], ch=get_client())


def _copy_above(row: Any, tombstone: int, source_trace: str | None) -> dict[str, Any]:
    """The version row of `row` at a new version above `tombstone`."""
    import server.memory.store as memory_repo

    changes = {} if source_trace is None else {"source_trace": source_trace}
    return memory_repo.build_memory_version_row(
        row,
        version=_above_lift_band(tombstone),
        updated_at=memory_repo.written_now(),
        **changes,
    )


async def _strong_head(row: Any, *, as_caller: bool = False) -> Any:
    """The key's head under the identity of `row` and the name it is stored in, a tombstone
    included, read strongly whatever the caller may read: the request's label scope of a
    derived shadow, the bare shadow, would read every label set's rows there, and its
    scope of the namespace itself also reads the shadow rows the caller reads, and would
    pick a served one of those over the namespace's own head. In a request the head is
    noted for the call's audit rows only when the caller is served it (`_caller_served`):
    a note of a head the caller is not served would drop the call's audit row from its own
    audit list. With `as_caller`, such a head answers None, as a key with no head does. A
    worker judges every head served."""
    import server.memory.store as memory_repo

    identity = Identity(
        org=row.org,
        namespace=row.namespace,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
    )
    head = await memory_repo.get_by_key_for_write(
        identity, row.memory_key, fresh=True, strong=True, include_tombstoned=True
    )
    if head is None:
        return None
    if await _caller_served(head):
        audit_label.note(head)  # as `get_by_key` notes the head it serves
        return head
    return None if as_caller else head


async def _caller_served(row: Any) -> bool:
    """Whether the caller is served `row`, a version of the key a delete's check read
    whatever the caller may read: whether the request's label scope of the row's target
    keeps it (`_admits`), as a read of the key's head under that scope does, a version an
    open publication request names included (`label_scope.REQUESTED_TABLES`). A worker,
    and a request with auth off, has no caller to hide a row from and judges every row, as
    its plain label scope reads them. A scope that cannot be loaded raises, and the check
    stays owed."""
    return current_auth() is None or (await _admits(row.org, row.namespace))(
        row, table="loom.memory"
    )


async def _write_tombstone_row(
    existing: Any,
    *,
    version: int,
    trace: str = "",
    refuse_value: bool = False,
    exact: bool = False,
    expire_reason: str = "",
    moved_to: str = "",
    owed: dict[str, Any] | None = None,
) -> None:
    """The loom.memory tombstone of `existing` at `version`, `trace` as its source_trace,
    and `expire_reason` in place of the reason the row carries when one is given;
    `moved_to` names the row memory.move wrote in its place (`duplicate_of`). Inside a
    removal its store records (`governance_journal.removal` with `at_store_write`), the
    removal's governance record goes once the tombstone is admitted: under Postgres in its
    commit (`commit_pending`), on ClickHouse inside the write fence once the head compare
    and the refusal checks passed, right before the first write (`record_pending`). So a
    tombstone refused over a head that moved leaves no record. `owed`: the
    memory.delete_version check the tombstone owes, which goes right after that record, so
    no check is owed without its record: under Postgres its job, which the tombstone's
    commit inserts (`pg_delete_checks.job`), on ClickHouse its `done = 0` row. With `owed`,
    an org move's refusal before the tombstone is raised as `_RefusedBeforeSend`, which
    memory.delete_version answers as that refusal: of either ClickHouse row inside the
    fence, or of the Postgres commit, which takes the record and the job with it. No
    tombstone was sent and no check is owed, though on ClickHouse the record stands when
    the move refused the check row. A kept row's open publication requests close as gone
    once its tombstone is in (`publish_requests.close_on_removal`)."""
    import server.memory.store as memory_repo
    from server.memory.app import publish_requests
    from server.observability.otel import traced

    async def admitted() -> None:
        try:
            await governance_journal.record_pending()
            if owed is not None:
                await memory_repo.record_delete_check(owed, done=False)
        except OrgMovingError as e:
            if owed is None:
                raise
            raise _RefusedBeforeSend(e) from e

    now = datetime.now(UTC)
    # build_memory_version_row carries every live column forward (avoiding
    # silent column loss); only the tombstone deltas override.
    tombstone_row = memory_repo.build_memory_version_row(
        existing,
        version=version,
        updated_at=memory_repo.written_now(),
        tombstoned_at=now,
        source_trace=trace,
        expires_at=None,
        **({"expire_reason": expire_reason} if expire_reason else {}),
        **({"duplicate_of": moved_to} if moved_to else {}),
    )
    with traced("ch.insert.memory.tombstone", table="loom.memory"):
        try:
            # Over the head it read: a lock taken since is never dropped by the tombstone.
            await memory_repo.insert_versions_over_heads(
                [tombstone_row],
                [existing],
                ch=get_client(),
                exact=exact or refuse_value,
                refuse_values=refuse_value,
                caused=[pg_delete_checks.job(owed)] if owed is not None and pg.enabled() else [],
                before_write=None if pg.enabled() else admitted,
            )
        except OrgMovingError as e:
            # Under Postgres only the commit's write trigger raises it, and the commit rolled
            # back; on ClickHouse one past `admitted` refused the tombstone, owing the check.
            if owed is None or not pg.enabled():
                raise
            raise _RefusedBeforeSend(e) from e
    await publish_requests.close_on_removal(existing)


async def _retire_derived(
    existing: Any,
    *,
    version: int,
    op: str,
    only_its_chunks: bool = False,
    strict: bool = False,
    carried: tuple[int, datetime] | None = None,
    types: Mapping[str, Removed] | None = None,
    keep_runs: bool = False,
    own_type: bool = True,
    summaries: bool = True,
    swept: Mapping[str, Removed] | None = None,
    served: Callable[[Any], bool] | None = None,
) -> tuple[int, int]:
    """Retire what was derived from the row a tombstone at `version` removed
    (`_retire_followers`, which `strict`, `carried`, `types`, `own_type` and `swept` bound
    as `loom restore-carry` carries a delete) and judge the summaries built from its key
    (`_retire_summaries`, which counts those `served` keeps). Without `summaries` the
    summaries are left: no delete but a clear's or a sweep's removed the row or a later
    one. Returns how many consolidated summaries it tombstoned and downgraded."""
    await _retire_followers(
        existing,
        version=version,
        op=op,
        only_its_chunks=only_its_chunks,
        strict=strict,
        carried=carried,
        types=types,
        keep_runs=keep_runs,
        own_type=own_type,
        swept=swept,
    )
    if not summaries:
        return 0, 0
    return await _retire_summaries(existing, op=op, served=served, strict=strict)


async def _retire_followers(
    existing: Any,
    *,
    version: int,
    op: str,
    only_its_chunks: bool = False,
    strict: bool = False,
    carried: tuple[int, datetime] | None = None,
    types: Mapping[str, Removed] | None = None,
    keep_runs: bool = False,
    own_type: bool = True,
    swept: Mapping[str, Removed] | None = None,
    key_live: bool = False,
) -> None:
    """Retire what follows the row a tombstone at `version` removed, the summaries of its
    key aside: its vectors, its chunks (`_retire_searched`), a procedure's run ledger at
    its key (unless `keep_runs`: a caller that may keep another row at the key leaves the
    ledger to its purge, which takes the procedure's own runs) and a decision's record.
    The ledger and the record are the key's, written under its target whichever name the
    row is stored under, so with `key_live` (a person's kept version removed while the
    shared one stays) both stay. Each write is best effort, logged and passed, unless
    `strict` (`loom restore-carry`, which fails the entry and finishes the delete on its
    next run): the first failure raises. `carried`, the version and time (naive UTC, to
    the second) of the delete `loom restore-carry` carries, bound it as they bound that
    delete: vectors and records below the version, chunks by the time. A backup that
    copied the derived tables after a later write holds that write's rows, which the
    delete never removed. Its records are the row's writer's, and they go by the row's
    type and by `types`, those of the rows the delete removed, each bounded by the last
    delete that removed a row of it: a copy's head older than it may be of another type. A
    procedure's runs, which are the key's, whoever recorded them, go only when a delete
    removed a procedure, by the time of the last that did: another writer's procedure may
    record a run at the key after a delete of one and before a later delete of another
    type, and a copy's head of a procedure the deletes did not remove left them. Without
    `own_type` the row's own type's records are left: a carried clear's tombstone of it
    removed no type, and they stay as the store keeps them, while what `types` names goes,
    and so do the records of each kind `swept` names, which a blacklist sweep retired,
    below the last sweep that did."""
    import server.memory.store as memory_repo

    below, before = (version, None) if carried is None else carried
    types = types or {}
    swept = swept or {}
    await _retire_searched(
        existing,
        version=version,
        op=op,
        only_its_chunks=only_its_chunks,
        strict=strict,
        carried=carried,
    )
    target = naming.target_of(existing.namespace)
    # A procedure's run ledger goes with it, unless the caller leaves it to its purge of
    # the key (`keep_runs`) or the key stays live (`key_live`). Best-effort unless strict:
    # the tombstone above is the erasure of record; a ledger failure is logged, not raised,
    # and namespace erasure sweeps it anyway.
    # A carried delete's go by the last delete that removed a procedure, if any did: a
    # copy's head of a procedure older than it was no procedure the deletes removed.
    procedure = types.get("procedural")
    ran = existing.memory_type == "procedural" if before is None else procedure is not None
    if ran and not (keep_runs or key_live):
        try:
            if before is None or procedure is None:
                await memory_repo.delete_procedure_runs_by_key(
                    existing.org, target, existing.memory_key
                )
            else:
                await memory_repo.delete_procedure_runs_before(
                    existing.org, target, existing.memory_key, procedure.at, apply=True
                )
        except Exception as e:  # the tombstone stands
            if strict:
                raise
            log.warning(
                "%s: procedure_runs cascade failed for %s: %s",
                op,
                existing.memory_key,
                error_summary(e),
            )
    # A kind's record is retired once its writer's row is gone, or reads of the record
    # (a run's decisions on run.get) keep serving the text the writer deleted, but not
    # while the key's shared version stays (`key_live`); under Postgres the tombstone's
    # publication retires it (`pg_publish.retire_kind_records`).
    kinds = ({existing.memory_type} if own_type else set()) | set(types) | set(swept)
    kinds &= KIND_TYPES
    if kinds and not key_live and not pg.enabled():
        try:
            # Of a kind the deletes removed or a sweep did, below the last that did.
            bounds = {KINDS[t].schema: below for t in kinds} | _schema_bounds(types, swept)
            for schema, bound in sorted(bounds.items()):
                await _retire_records(existing, schema=schema, version=bound, carried=carried)
        except Exception as e:  # the tombstone stands
            if strict:
                raise
            log.warning(
                "%s: %s record not retired for %s: %s",
                op,
                existing.memory_type,
                existing.memory_key,
                error_summary(e),
            )


async def _retire_summaries(
    existing: Any,
    *,
    op: str,
    served: Callable[[Any], bool] | None = None,
    leave_served: bool = False,
    strict: bool = False,
) -> tuple[int, int]:
    """Judge the summaries built from `existing`'s key, read under its target and the
    target's derived shadow, once the key's versions are tombstoned: one none of whose
    sources has a live version under either name goes too, and the rest say something
    their evidence no longer supports, so each is downgraded to `conflicted` (review
    queue) with a `stale-source:<key>` tag. `served`, the request's label condition
    (`label_scope.admits`), picks the summaries counted; with `leave_served` those are
    left as they are (`downgrade_consolidated_dependents`). Best effort, as the delete
    never fails on it, unless `strict` (`loom restore-carry`): returns how many it
    tombstoned and downgraded, none when it failed."""
    import server.memory.store as memory_repo

    try:
        return await memory_repo.downgrade_consolidated_dependents(
            existing.org,
            existing.namespace,
            existing.memory_key,
            ch=get_client(),
            served=served,
            leave_served=leave_served,
            strict=strict,
        )
    except Exception as e:  # the tombstone stands
        if strict:
            raise
        log.warning(
            "%s: dependent summaries not downgraded for %s: %s",
            op,
            existing.memory_key,
            error_summary(e),
        )
        return 0, 0


async def _retire_searched(
    existing: Any,
    *,
    version: int,
    op: str,
    only_its_chunks: bool = False,
    strict: bool = False,
    carried: tuple[int, datetime] | None = None,
) -> None:
    """Retire what search serves of the row a tombstone at `version` removed: its vectors
    and, for a searchable type, its verbatim chunks (`_retire_chunks`, `only_its_chunks`:
    those of its own value, not a newer one's), best effort unless `strict`, and for a
    delete `loom restore-carry` carries (`carried`) the vectors below its version and the
    chunks by its time."""
    import server.memory.store as memory_repo

    below, before = (version, None) if carried is None else carried
    # Propagate the tombstone to memory_embeddings — search reads that table, so without it
    # soft-deleted memories keep surfacing. Each live row of the key (one per scope and
    # embedding model) is re-emitted with every column and its vectors carried, so it
    # collapses onto the original under the RMT sort key. Every memory type takes this path:
    # the set paths skip the row for a non-searchable type, but the table can hold one anyway
    # (dim-0 stubs, rows other paths wrote). A key with no live row writes nothing.
    try:
        await memory_repo.tombstone_embeddings_for_key(
            existing.org,
            existing.namespace,
            existing.agent,  # the row's own identity, which may differ from the caller's
            existing.user_id,
            existing.session_id,
            existing.memory_key,
            ts=naive_utc_now(),
            version=below,
            ch=get_client(),
        )
    except Exception as e:  # the memory row tombstone already landed; best effort unless strict
        if strict:
            raise
        log.warning("memory_embeddings tombstone write failed (non-fatal): %s", error_summary(e))

    # The verbatim chunks a long value wrote under this key go with it, or search keeps
    # lifting a deleted fact through its own body.
    if is_searchable_type(existing.memory_type):
        await _retire_chunks(
            existing,
            version=version,
            op=op,
            only_its_own=only_its_chunks,
            strict=strict,
            before=before,
        )


async def handle_memory_clear(input: MemoryClearInput) -> MemoryClearOutput:
    """Bulk-tombstone for `memory.clear`.

    Defenses: a concrete `user_id` or `agent` other than `'-'` is required (`"*"` opens
    an axis; a scope-less clear is the job of `erasure.request` with
    `scope_type: namespace`), and `confirm_subject` must match one (guard against
    UI-dropdown accidents).

    Same tombstone semantics as `memory.delete`.

    The clear tombstones every live head of its filter, and leaves the locked and protected
    ones, whatever the caller is served. It reads only rows stored under the namespace's own
    name, never a derived shadow's, so a head it counts is kept from its caller only by a
    removal they do not hold. The answer counts them only where the caller's label scope
    leaves out no row of the namespace (`LabelScope.leaves_out`, decided before the clear,
    which also holds where the removals could not be read): elsewhere `rows_affected` is
    `{}` and every count 0, since a count would tell the caller of a head they are not
    served.
    """
    import server.memory.store as memory_repo

    # "*" opens an axis as it does on reads; matched literally it would clear nothing.
    user_id = None if input.user_id == "*" else input.user_id
    agent = None if input.agent == "*" else input.agent
    # One axis must name someone: "-" (no user, no agent) beside an open axis selects most
    # of a namespace, which is erasure's job too, and anyone can type it to confirm.
    named = [v for v in (user_id, agent) if v not in (None, "-")]
    if not named:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "MISSING_SCOPE",
                "message": (
                    "memory.clear requires a concrete `user_id` or `agent` other than '-' "
                    '("*" means every value of that field). Clearing a whole namespace is an '
                    "erasure: its admin asks for it with erasure.request and scope_type "
                    "namespace over HTTP, with `loom erasure request --namespace <namespace>`, "
                    "or with Erase data on the dashboard."
                ),
            },
        )
    if input.confirm_subject not in named:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CONFIRM_SUBJECT_MISMATCH",
                "message": (
                    "`confirm_subject` must equal the concrete user_id or agent "
                    'being cleared ("*" and "-" never confirm). This is a mid-weight '
                    "defense against destructive UI-dropdown accidents."
                ),
            },
        )

    async def announce_page(rows: list[dict[str, Any]]) -> None:
        await webhooks.announce([("memory.tombstoned", row) for row in rows])

    scope = await label_scope.scope(input.org, [input.namespace])
    counted = not scope.leaves_out(input.namespace)
    # The tombstoned rows are read back only for a namespace with a webhook that takes them.
    subscribed = await webhooks.subscribers(input.org, input.namespace, "memory.tombstoned")
    # The record names the filter, not the rows: the clear tombstones what it finds. An
    # open axis (the session's always) is "*" in the body and the identity columns alike,
    # never "-", which is the value of a row with no agent, user or session.
    scope_agent = "*" if agent is None else agent
    scope_user = "*" if user_id is None else user_id
    filter_ = {
        "agent": scope_agent,
        "user_id": scope_user,
        "session_id": "*",
        "before": naive_utc_now().isoformat(),
    }
    cutoff: list[tuple[datetime, int]] = []
    async with governance_journal.removal(
        "memory.clear",
        org=input.org,
        namespace=input.namespace,
        body=filter_,
        actor=writer_actor(),
        agent=scope_agent,
        user_id=scope_user,
        session_id="*",
        at_store_write=pg.enabled(),
    ):
        counts = await memory_repo.bulk_tombstone_scope(
            org=input.org,
            namespace=input.namespace,
            user_id=user_id,
            agent=agent,
            on_tombstoned=announce_page if subscribed else None,
            on_cutoff=lambda at, version: cutoff.append((at, version)),
        )
    locked_skipped = int(counts.pop("locked_skipped", 0) or 0)
    at, version = cutoff[0] if cutoff else (None, 0)
    skipped_protected = int(counts.pop("skipped_protected", 0) or 0)
    if not counted:
        counts, locked_skipped, skipped_protected = {}, 0, 0
    return MemoryClearOutput(
        cleared_at=naive_utc_now(),
        rows_affected=counts,
        total=sum(counts.values()),
        locked_skipped=locked_skipped,
        tombstoned_at=at,
        version=version,
        skipped_protected=skipped_protected,
    )


def clear_audit_subject(input: MemoryClearInput, response: Any) -> dict[str, Any]:
    """What a memory.clear's audit row records: the input as the default subject shapes
    it, and, under the ClickHouse authority, the second each of its tombstones carries, in
    Unix seconds, and their version, each as decimal text: `loom restore-carry export`
    proves a tombstone the clear wrote by them (`restore_carry._cleared`), and none it did
    not, such as an expiry while it ran. The input alone when the answer names neither."""
    from server.observability import audit

    subject = audit.input_subject(input)
    if not isinstance(response, Mapping) or not response.get("version"):
        return subject
    at = response.get("tombstoned_at")
    if (when := as_aware_utc(at if isinstance(at, datetime) else parse_iso_dt(at))) is not None:
        subject["tombstoned_at"] = str(int(when.timestamp()))
        subject["version"] = str(int(response["version"]))
    return subject


def _touch_rows(
    input: MemoryTouchInput,
    wanted: list[str],
    by_key: dict[str, Any],
    new_expires_at: datetime | None,
    leaves: Callable[[Any], bool] | None,
) -> tuple[list[dict[str, Any]], list[Any], dict[str, int]]:
    """One version row for each wanted key that has a head, less those `leaves` keeps from
    ending sooner: the rows, the head each is built from, in the same order, and the version
    each key is written at."""
    import server.memory.store as memory_repo

    touch_rows: list[dict[str, Any]] = []
    touched: list[Any] = []
    versions: dict[str, int] = {}
    for key in wanted:
        existing = by_key.get(key)
        if existing is None:
            continue
        version = version_over(existing)
        # Mirror every persisted column; only the touch deltas override.
        overrides: dict[str, Any] = {"version": version, "expires_at": new_expires_at}
        if input.clear_expiry:
            # They told how and why the expiry just cleared would end the row.
            overrides |= {"on_expire": "", "expire_reason": ""}
        if input.on_expire:
            overrides["on_expire"] = input.on_expire
        if input.expire_reason:
            overrides["expire_reason"] = input.expire_reason[:512]
        row = memory_repo.build_memory_version_row(existing, **overrides)
        if leaves and protection.refused_change(row, existing) and leaves(existing):
            continue
        versions[key] = version
        touch_rows.append(row)
        touched.append(existing)
    return touch_rows, touched, versions


async def handle_memory_touch(
    input: MemoryTouchInput,
    *,
    expected_version: int | None = None,
    failed: FailedMirrors | None = None,
) -> MemoryTouchOutput:
    """Change only the expiry: write a new RMT(version) row with the same
    value and every other column, and the new (or cleared)
    expires_at. Cheaper than a full set, and it leaves entities, conflict
    state and reinforcement untouched. `memory_keys` does the same for many
    keys of one identity in one read, one insert and one batched embedding
    re-emit, and leaves a memory the namespace's protection keeps from ending sooner,
    which a touch of that one key is refused.

    `expected_version`, for a call with one `memory_key`, is the head its caller
    resolved: the touch is written only over that version (409 when the key's live
    head is another or gone, and the insert is exact), so an expiry built from a head
    never lands above a write its caller did not see.

    `failed` collects a failed search mirror for a caller that records its rows' failures
    once (`memory.apply`); without it the touch records its own."""
    if input.clear_expiry_at_version is not None:
        if expected_version is not None:
            raise ValueError("the touch already names a version")
        expected_version = int(input.clear_expiry_at_version)
        input = input.model_copy(update={"clear_expiry": True, "clear_expiry_at_version": None})
    if expected_version is not None and input.memory_keys:
        raise ValueError("`expected_version` names the head of one `memory_key`")
    if input.memory_keys:
        return await protection_gate.rejudged_apart(
            lambda held: _touch(input, failed=failed, held=held), "expire"
        )
    try:
        return await _touch(input, expected_version=expected_version, failed=failed)
    except SourceDeletedError as e:
        e.extra["retryable"] = True  # nothing was written, though a touch is not idempotent
        raise


async def _touch(
    input: MemoryTouchInput,
    *,
    expected_version: int | None = None,
    failed: FailedMirrors | None = None,
    held: Callable[[Any], bool] | None = None,
) -> MemoryTouchOutput:
    """One pass of `handle_memory_touch`, which leaves a served head `held` is true for."""
    import server.memory.store as memory_repo

    own = failed is None
    if failed is None:
        failed = FailedMirrors("memory.touch")
    ch = get_client()
    ident = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # The caller's user's rows only, as memory.delete reads them: under `*` another user's
    # newer row of a key does not take the new expiry.
    scope = user_scope(input.user_id)
    leaves = None
    if input.memory_keys:
        leaves = await protection_gate.skipper(input.org, input.namespace, "expire", ch=ch)
        wanted = list(dict.fromkeys(k for k in input.memory_keys if k))
        rows = (
            await memory_repo.get_many_by_keys(ident, wanted, ch=ch, strong=True, scope=scope)
            if scope is not None
            else []
        )
    else:
        wanted = [input.memory_key]
        one = (
            await memory_repo.get_by_key(
                ident,
                input.memory_key,
                fresh=True,  # touch follows set
                strong=True,  # the head feeds a write
                scope=scope,
            )
            if scope is not None
            else None
        )
        if expected_version is not None:
            assert_head_at(one, expected_version)
        rows = [one] if one is not None else []
    by_key = {r.memory_key: r for r in rows}
    for r in rows:
        _lock.assert_unlocked(r, "expire", op="memory.touch")

    new_expires_at = None
    if not input.clear_expiry:
        new_expires_at = datetime.now(UTC) + timedelta(seconds=input.ttl_seconds or 0)
    naive_expiry = new_expires_at.replace(tzinfo=None) if new_expires_at else None
    free = {k: r for k, r in by_key.items() if held is None or not (holds_fact(r) and held(r))}
    touch_rows, touched, versions = _touch_rows(input, wanted, free, new_expires_at, leaves)
    if touch_rows:

        def revived() -> None:
            # A row that had expired holds its pairs again and writes no edge: the walks
            # remembered while it held none are dropped. A touch of a live row records
            # nothing. Called once the rows are in, so a call that raises after that
            # (holder cleanup cancelled, a publication that fails) still records it.
            for existing, row in zip(touched, touch_rows, strict=True):
                graph_write_marks.mark_revision(existing, row, str(row["content_sha256"]))

        async def settled() -> None:
            # The single-valued relations of a row that holds again are settled once the
            # rows are in ClickHouse, which under Postgres is after their publication:
            # the settle reads the holders there.
            for existing, row in zip(touched, touch_rows, strict=True):
                graph_write_marks.settle_revision(existing, row, str(row["content_sha256"]))

        await memory_repo.insert_versions_over_heads(
            touch_rows,
            touched,
            ch=ch,
            exact=expected_version is not None,
            on_commit=revived,
            landed=settled,
        )
        # search filters on the denormalized memory_embeddings.expires_at, so mirror the new
        # expiry there or a touched row vanishes from search at its old expiry. A versioned
        # re-emit of the keys' live embedding rows, not an in-place UPDATE (which would leave
        # a patch part on the vector table); many keys go as one batch. Non-fatal: the
        # loom.memory write above already committed, and a failure is recorded for
        # `projection_repair`, which copies each head's expiry onto its vectors.
        mirror = [
            (
                (r.org, r.namespace, r.agent, r.user_id, r.session_id, r.memory_key),
                {
                    "expires_at": naive_expiry,
                    **(
                        {"version": versions[r.memory_key]}
                        if is_content_hash(r.content_sha256)
                        else {}
                    ),
                },
            )
            for r in (by_key[k] for k in versions)
            # a 'high' head keeps no vector: never copy one forward under it
            if is_embedded(r.memory_type, r.sensitivity)
        ]
        if mirror:
            try:
                # Without a hash, update expiry at the vector's next version only.
                hashes = {
                    key: by_key[key[-1]].content_sha256 for key, ov in mirror if "version" in ov
                }
                await memory_repo.reemit_embedding_rows_for_keys(mirror, ch=ch, of_content=hashes)
            except Exception as e:  # noqa: BLE001 — expiry mirror is best-effort; memory rows already updated
                log.warning("memory_embeddings expiry mirror failed (non-fatal): %s", e)
                # A replayed demote copies the head's expiry, confidence and tags.
                failed.add([(key, versions[key[-1]], "demote") for key, _ in mirror], e)
            if own:
                await failed.record()

    results = [
        MemoryTouchResult(
            memory_key=k,
            touched=k in versions,
            version=versions.get(k),
            expires_at=naive_expiry if k in versions else None,
        )
        for k in wanted
    ]
    if not input.memory_keys:
        r0 = results[0]
        return MemoryTouchOutput(touched=r0.touched, version=r0.version, expires_at=r0.expires_at)
    return MemoryTouchOutput(
        touched=bool(versions),
        expires_at=naive_expiry if versions else None,
        results=results,
        touched_count=len(versions),
        skipped_protected=[k for k in wanted if k in by_key and k not in versions],
    )


def _by_id_output(row: Any, *, sha: str, omit_value: bool, **extra: Any) -> MemoryGetByIdOutput:
    """The memory.get_by_id answer for one stored row; `extra` carries the instruction
    refs and what only an answer for another time has."""
    return MemoryGetByIdOutput(
        found=True,
        sensitivity=str(getattr(row, "sensitivity", "") or ""),
        memory_id=row.memory_id,
        namespace=row.namespace,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        value=None if omit_value else row.value,
        confidence=row.confidence,
        version=row.version,
        created_at=row.created_at,
        expires_at=row.expires_at,
        on_expire=getattr(row, "on_expire", "") or "",
        expire_reason=getattr(row, "expire_reason", "") or "",
        valid_at=getattr(row, "valid_at", None),
        valid_to=getattr(row, "valid_to", None),
        pinned=row.pinned,
        # The hash of a short secret names it as well as the value does.
        content_sha256="" if omit_value else sha,
        verified_by=getattr(row, "verified_by", "") or "",
        actor=getattr(row, "actor", "") or "",
        source_class=fenced_class(getattr(row, "source_class", "") or ""),
        **_lock.lock_state(row),
        verified_at=getattr(row, "verified_at", None),
        # From the stored hash, also when the answer omits it.
        verification=_trust.verification_state(
            getattr(row, "verified_by", ""), getattr(row, "verified_sha256", ""), sha
        ),
        kind_state=kind_state(row.memory_type, row.tags),
        **extra,
    )


async def _history_namespace_of_id(org: str, memory_id: str) -> str | None:
    """The one target whose history, or its derived shadow's, holds `memory_id` and that
    the caller reaches, as `id_namespace.one_reached_holder` answers it for a live head. An
    id deleted since has no live head, so a read of the past finds its namespace here."""
    from server.memory.app.id_namespace import one_reached_holder
    from server.memory.store import past_time as past_time_store

    # A revision may have held the id under a target and its derived shadow: one target.
    stored = await past_time_store.namespaces_of_id(org, memory_id)
    return await one_reached_holder(org, sorted({naming.target_of(n) for n in stored}))


async def _memory_get_by_id_at(
    input: MemoryGetByIdInput, instants: Instants
) -> MemoryGetByIdOutput:
    """memory.get_by_id for another time. The id's namespace is authorized as for a read
    with no time field; an id the caller cannot reach, an erased one and one that never
    existed answer alike, coverage included."""
    import uuid

    from server.memory.app.id_namespace import namespace_for_id

    def missing() -> MemoryGetByIdOutput:
        # As an id no namespace holds answers, so the call's ledger row names none.
        request_work.drop_row_namespace()
        blank = past_time.unresolved(instants)
        verdict: Verdict = "no_recorded_assertion" if instants.settled else "pending"
        return MemoryGetByIdOutput(found=False, verdict=verdict, coverage=blank.coverage)

    try:
        memory_id = str(uuid.UUID(input.memory_id))
    except ValueError:
        return missing()
    namespace = await namespace_for_id(input.org, memory_id, strong=False)
    live = namespace is not None
    if namespace is None:
        namespace = await _history_namespace_of_id(input.org, memory_id)
    collection = ""
    if namespace is None and (
        found := await decision_mirror.collection_of_id(input.org, memory_id)
    ):
        # A per-item decision with a live head: its versions are read once the list of
        # the item it governs from admits the caller now.
        (collection, namespace), live = found, True
    if namespace is None:
        return missing()
    # A per-item decision's key is read as private work until its item's list admits the
    # caller, so a refused one answers as an id nobody holds, its `Server-Timing` included.
    # A label condition that could not verify still marks the request's ledger row.
    with private_answer(bool(collection)):
        key = await past_time.key_of_id(input.org, namespace, memory_id, live=live)
    if key is None:
        return missing()
    # The item a per-item decision governs from, whose list admits the caller; '' else.
    item = (
        await decision_mirror.admitted_item(input.org, collection, namespace, key[3])
        if collection
        else ""
    )
    if collection and not item:
        return missing()
    if collection:
        decision_mirror.note_admitted_item(input.org, collection, namespace, key[3], item)
    read = await past_time.read_keys(
        input.org,
        namespace,
        key[:3],
        [key[3]],
        instants,
        stated_dates_only=input.stated_dates_only,
        widen=False,
        admitted=True,
        shown=collection,
    )
    answer = read.answers[key[3]]
    row = answer.row
    if row is not None and _row_unreadable(row, getattr(input, "user_id", None)):
        return missing()
    if answer.dropped:
        return missing()
    await gate_row("memory.get_by_id")
    if row is not None and str(row.memory_id) != memory_id:
        # The version that decides belongs to another id of the same key.
        return MemoryGetByIdOutput(
            found=False, verdict="no_recorded_assertion", coverage=read.coverage
        )
    if not answer.found or row is None:
        status = row.status if answer.verdict == "withdrawn" and row is not None else None
        return MemoryGetByIdOutput(
            found=False, verdict=answer.verdict, status=status, coverage=read.coverage
        )
    if not answer.serves_value:
        marker = _by_id_marker(row, answer, read.coverage)
        if collection:
            _as_per_item(marker, collection)
        return marker
    fields = item_fields(answer)
    omit_value = answer.high and input.omit_high_value
    from server.memory.app.read_receipts import note_row

    note_row(row, high=answer.high)
    if answer.high and not omit_value:
        await past_time.audit_high_reads(
            input.org,
            collection or namespace,
            "-",
            [(row.memory_key, row)],
            mirror=namespace,
            item_hmac=decision_mirror.item_hmac(namespace, item),
        )
    out = _by_id_output(
        row,
        sha=served_content_sha256(row.value),
        omit_value=omit_value,
        status=row.status,
        coverage=read.coverage,
        **fields,
    )
    out.sensitivity = answer.sensitivity
    if collection:
        _as_per_item(out, collection)
    return out


def _by_id_marker(
    row: MemoryRow, answer: past_time.KeyAnswer, coverage: Coverage | None
) -> MemoryGetByIdOutput:
    """memory.get_by_id's answer at another time for a version it serves no text of (a
    refused or redacted one): what the version is and the class the fence reads the text
    it still carries by (`provenance.fenced_class`)."""
    return MemoryGetByIdOutput(
        found=True,
        memory_id=str(row.memory_id),
        namespace=row.namespace,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        version=row.version,
        created_at=row.created_at,
        valid_to=row.valid_to,
        sensitivity=answer.sensitivity,
        actor=row.actor,
        source_class=fenced_class(row.source_class),
        status=row.status,
        coverage=coverage,
        **item_fields(answer),
    )


def _not_served() -> MemoryGetByIdOutput:
    """memory.get_by_id's answer for a row its namespace holds and the read does not serve
    (outside the caller's read scope, or past its expiry), and for an id whose lookup
    found no namespace the caller reads it in. It is the answer for an id no namespace
    holds, so the call's ledger row names no namespace either and the answer carries no
    `mirrored` mark (`request_work.drop_row_namespace`)."""
    request_work.drop_row_namespace()
    return MemoryGetByIdOutput(found=False)


async def handle_memory_get_by_id(
    input: MemoryGetByIdInput, *, to_reader: bool = False, in_namespace: str | None = None
) -> MemoryGetByIdOutput:
    """Resolve an opaque memory_id to the full memory row (latest version,
    non-tombstoned). `to_reader`: with the state of the code it is linked to and what it
    names that a replaced decision was about. `in_namespace`: the namespace an in-process
    caller names for the row, read there and in no other holder of the id; a read with a
    time field resolves by the id alone and takes none. Returns found=False if no row
    matches."""
    import server.memory.store as memory_repo
    from server.memory.app.id_namespace import namespace_for_id, namespace_named, requested_only

    instants = past_time.instants_of(
        "memory.get_by_id",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        stated_dates_only=input.stated_dates_only,
        todays={
            "with_entity_types": input.with_entity_types,
            "include_review_text": input.include_review_text,
        },
    )
    if instants is not None:
        if in_namespace is not None:
            raise ValueError("a read at a past time takes no named namespace")
        return await _memory_get_by_id_at(input, instants)
    # Addressed by an org-wide id: the transport had no namespace to bind, so a
    # namespace the caller cannot read is hidden, not refused.
    # The collection a per-item decision is served under; '' for any other row.
    collection = ""
    if in_namespace is None:
        # A row an open publication request lets the caller read is resolved too: the label
        # scope of the read below serves that version alone.
        namespace = await namespace_for_id(
            input.org, input.memory_id, strong=False, via_request=True
        )
        if namespace is None and to_reader:
            # No grant opens a mirror: a reader reads a per-item decision through its
            # collection and the list of the item it governs from.
            found = await decision_mirror.collection_of_id(input.org, input.memory_id)
            if found is not None:
                collection, namespace = found
    else:
        namespace = await namespace_named(input.org, in_namespace)
    if namespace is None:
        # A lookup by the id serves no row: its answer is `_not_served`'s. A caller in
        # process named the namespace, and its call keeps its own note and marks.
        return _not_served() if in_namespace is None else MemoryGetByIdOutput(found=False)
    # A per-item decision's row is read as private work until its item's list admits the
    # caller, so a refused one answers as an id nobody holds, its `Server-Timing` included.
    # A label condition that could not verify still marks the request's ledger row.
    with private_answer(bool(collection)):
        row = await memory_repo.get_by_id(
            input.memory_id,
            org=input.org,
            namespace=namespace,
            fresh=True,
            scope=request_scope(),
        )
    # A reader list that leaves the caller out is the same answer as an id the namespace
    # does not hold: a count would confirm it.
    if (
        row is None
        or _row_unreadable(row, getattr(input, "user_id", None))
        or (
            in_namespace is None
            and not collection
            and await requested_only(input.org, namespace, row)
        )
    ):
        return _not_served()
    # The item a per-item decision governs from, whose list admits the caller; '' else.
    item = await _per_item_admitted(input.org, collection, namespace, row) if collection else ""
    if collection and not item:
        return _not_served()
    # A row past its expiry is served to nobody, as memory.get serves its key to nobody.
    # The id lookup may have checked the reviewer without marking the answer for the
    # documents the row used.
    if protection.expired(row) or not await per_item_marks.served(input.org, namespace, [row]):
        return _not_served()
    await gate_row("memory.get_by_id")
    high = str(getattr(row, "sensitivity", "") or "") == "high"
    # A caller that only names the row (the dashboard's conflict peer) never reads a
    # high value, so nothing sensitive was read and nothing is audited.
    omit_value = high and input.omit_high_value
    sha = served_content_sha256(row.value)
    from server.memory.app.read_receipts import note_row

    note_row(row)
    if high and not omit_value:
        # Key-only read of a 'high' row: audited. Never raises.
        from server.observability import audit as _audit

        note_budget_shape("audited")
        await _audit.emit(
            "memory.sensitive_read",
            org=input.org,
            namespace=collection or row.namespace,
            # The reader, from the token; get_by_id names no agent to fall back on.
            actor=writer_actor("-"),
            subject={
                "memory_id": str(row.memory_id),
                "memory_key": row.memory_key,
                # A per-item decision's row, filed under its collection, names the item
                # whose list admitted the caller by its keyed hash: only a reader the
                # decision is served to is served it.
                **audit_label.per_item_field(
                    row,
                    collection,
                    namespace,
                    decision_mirror.item_hmac(namespace, item),
                ),
            },
        )
    from server.memory.app.instructions import instruction_refs_of

    async def names() -> names_replaced.RowMarks:
        if not to_reader or omit_value:  # a mark quotes a name out of the value
            return names_replaced.RowMarks()
        return await names_replaced.row_marks(input.org, row, op="memory.get_by_id")

    refs, upstream_read, replaced, trust = await asyncio.gather(
        instruction_refs_of(
            input.org, row.namespace, str(row.memory_id), sha, op="memory.get_by_id"
        ),
        upstream_changes(input.org, row, scope=request_scope(), op="memory.get_by_id"),
        names(),
        row_trust(
            input.org,
            row,
            with_reviews=input.include_reviews,
            guidance_op="memory.get_by_id",
            review_item=item if input.include_review_text and not omit_value else None,
        ),
    )
    if omit_value and trust.fields is not None:
        # The decision's people, check flags, quote and proposed revision hold its words.
        trust = trust._replace(fields=without_words(trust.fields))
    out = _by_id_output(
        row,
        sha=sha,
        omit_value=omit_value,
        instruction_refs=refs,
        upstream_changes=upstream_read.changes,
        upstream_changes_more=upstream_read.more,
        names_replaced=list(replaced.marks),
        names_replaced_more=replaced.more,
        review_record_version=(
            trust.fields.review_record_version
            if input.include_review_text and not omit_value and trust.fields is not None
            else None
        ),
        review_text=(
            trust.fields.review_text
            if input.include_review_text and not omit_value and trust.fields is not None
            else None
        ),
        # A per-item decision's label view would name the mirror.
        label=None if collection else await labels.view_of(input.org, row, disclosable=True),
    )
    apply_row_trust(out, trust, upstream_state=upstream_read.state)
    if to_reader:
        set_states([(out, row)], await read_states("memory.get_by_id", input.org, [row]))
    if input.with_entity_types and omit_value:
        # The row's entity names are its content: the answer serves none, so it types none.
        out.entity_types, out._entity_types_read = {}, True
    elif input.with_entity_types:
        await _read_entity_types(out, input.org, row, op="memory.get_by_id")
    if collection:
        _as_per_item(out, collection)
        _item_words(out, trust, namespace, item)
    return out


def _row_unreadable(row: Any, user_id: str | None) -> bool:
    """Whether `row`'s reader list leaves `user_id` out. An empty list admits the row."""
    from server.memory.domain.memory_readers import blocks, caller_principals, readers_of

    return blocks(readers_of(row), caller_principals(user_id))


async def _per_item_admitted(org: str, collection: str, mirror: str, row: Any) -> str:
    """The item `row`, read by id in `collection`'s mirror, governs from when it is a
    per-item decision the list of that item admits the caller to now; '' otherwise. An
    admitted decision's key and item then ride the call's access rows under the collection
    (`decision_mirror.note_admitted_item`)."""
    if row.memory_type != "decision":
        return ""
    key = str(row.memory_key)
    item = await decision_mirror.admitted_item(org, collection, mirror, key)
    if item:
        decision_mirror.note_admitted_item(org, collection, mirror, key, item, row)
    return item


def _as_per_item(out: MemoryGetByIdOutput, collection: str) -> None:
    """Serve a per-item decision under its collection, with `access: per_item` and no
    label view, which would name the mirror."""
    out.namespace, out.access, out.label = collection, decision_mirror.PER_ITEM, None


async def handle_memory_get_by_id_op(input: MemoryGetByIdInput) -> MemoryGetByIdOutput:
    """The memory.get_by_id op: `handle_memory_get_by_id` with what only a reader is served:
    on a read of the present, what it covered (`id_read_coverage`). A correction and a
    removal request read the row alone."""
    out = await handle_memory_get_by_id(input, to_reader=True)
    if out.coverage is None:
        out.coverage = id_read_coverage(out.found)
    return out
