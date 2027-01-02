"""conversation.{create,append,update,delete,get,list,search,...} handlers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from server.auth import authz
from server.auth.fail_closed import keeping_unverified, note_answered_unverified
from server.auth.fanout import namespaces_to_search
from server.clients._http_errors import (
    ConfigurationRefused,
    CredentialsRefused,
    provider_refusal,
    refused_key,
)
from server.clients._retry import last_failure
from server.core import ch_params, governance_journal, label_scope, naming, pg
from server.core.background import bounded_gather
from server.core.cursors import decode_cursor as _decode_cursor
from server.core.cursors import encode_cursor as _encode_cursor
from server.core.datetimes import naive_utc_now, naive_utc_now_seconds, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    EgressRefused,
    GatewayRequiredError,
    NotFoundError,
    OverloadedError,
    ProviderRefusedError,
    ProviderUnavailableError,
    RetryBudgetExhaustedError,
    ValidationError,
)
from server.core.hashing import sha256_text
from server.core.listed_names import quoted_name
from server.core.log_every import LogEvery
from server.core.naming import SENTINEL, named
from server.core.past_time import CLOCK_MARGIN_S
from server.core.pg_lease import PublicationPending
from server.core.read_envelope import CoverageView, fanout_coverage
from server.embedding import get_embedder
from server.embedding._provider import EmbedderInputTooLarge
from server.embedding.documents import document_vectors
from server.embedding.outage import refused_text, send_probe
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import ledger_reads
from server.erasure.app.saga_steps import SESSION_STEPS
from server.identity.app.conversation_logging import (
    check_may_set_logging,
    set_conversation_logging,
)
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.api.models_conversations import (
    CONVERSATION_REF_MAX_LENGTH,
    ConversationAppendInput,
    ConversationAppendOutput,
    ConversationCompactInput,
    ConversationCompactOutput,
    ConversationCreateInput,
    ConversationCreateOutput,
    ConversationDeleteInput,
    ConversationDeleteOutput,
    ConversationGetInput,
    ConversationGetOutput,
    ConversationImportInput,
    ConversationListInput,
    ConversationListOutput,
    ConversationListSavedMessagesInput,
    ConversationListSavedMessagesOutput,
    ConversationSavedStatusInput,
    ConversationSavedStatusOutput,
    ConversationSaveMessageInput,
    ConversationSaveMessageOutput,
    ConversationSearchInput,
    ConversationSearchOutput,
    ConversationSearchSavedMessagesInput,
    ConversationSearchSavedMessagesOutput,
    ConversationSetLoggingInput,
    ConversationSetLoggingOutput,
    ConversationThreadsInput,
    ConversationThreadsOutput,
    ConversationThreadSummary,
    ConversationUnsaveMessageInput,
    ConversationUnsaveMessageOutput,
    ConversationUpdateInput,
    ConversationUpdateOutput,
    _ConversationEntry,
    _ConversationHit,
    _SavedMessageHit,
    _SessionTurn,
)
from server.knowledge.app import (
    session_search,
    state_publish,
    state_saves,
    state_tombstones,
    thread_heads,
)
from server.knowledge.app.session_reach import my_writer_list, session_reach, token_creators
from server.knowledge.app.session_search import SessionQuery
from server.knowledge.domain.conversation_sketch import sketch
from server.knowledge.domain.conversations import (
    CLICKHOUSE_JSON_DEPTH,
    EMBEDDED_EXCERPT_CHARS,
    LISTED_MARGIN_CHARS,
    THREAD_EXCERPT_CHARS,
    clickhouse_refuses,
    metadata_object,
)
from server.knowledge.domain.data_uris import (
    SENSITIVITY_CHANGE,
    SensitivityChange,
    elide_data_uris,
)
from server.knowledge.domain.session_reach import delete_verdict
from server.knowledge.domain.session_refs import (
    SessionRef,
    by_label,
    excerpt,
    first_holder,
    format_ref,
    parse_ref,
)
from server.knowledge.store import erasure_hold, pg_threads, session_lexical
from server.llm import customer
from server.llm.embedding_route import Stored
from server.memory.app import after_write, labels
from server.memory.app.provenance import session_owner, writer_actor
from server.memory.domain.labels import LabelSet, Outcome
from server.memory.domain.sensitivity import (
    listed_text,
    reads_high,
    without_high,
)
from server.observability.budget_shape import note_budget_shape
from server.observability.genai import staged
from server.observability.otel import traced
from server.operations.base import Role
from server.operations.read_projection import project_rows
from server.settings.budgets import llm_max_tokens

if TYPE_CHECKING:
    from server.knowledge.domain.session_reach import Reach
    from server.knowledge.domain.session_refs import SessionHit
    from server.knowledge.store.conversations import (
        ConversationEmbeddingRow,
        MessageInsert,
        MessageRow,
        StoredEmbedding,
        StoredMessage,
        TurnHome,
    )

log = logging.getLogger(__name__)

# Why conversation.save_message did not index a turn (`indexed=False`).
SaveRefusal = Literal[
    "owner_mismatch", "deleted", "unsupported_role", "embed_failed", "high_sensitivity"
]

# Why search never embeds a turn ("" when it does): `ConversationAppendOutput.not_indexed`.
NeverEmbedded = Literal["", "role", "high_sensitivity"]

# How the repair walk's embed of a turn went (`finish_turn_embedding`).
TurnEmbedding = Literal["embedded", "failed", "left"]


async def _never_embedded_reason(role: str, content: str) -> NeverEmbedded:
    """Why search never embeds this turn: "role" for a system or tool turn,
    "high_sensitivity" for text that reads as high, "" when it embeds it. `reads_high`
    runs off the event loop: a turn can be megabytes long."""
    if role not in ("user", "assistant"):
        return "role"
    if await asyncio.to_thread(reads_high, content):
        return "high_sensitivity"
    return ""


class _LiveTurn(NamedTuple):
    """A live stored turn a re-sent append or import found, as read under the current
    embedder."""

    message: StoredMessage
    embedding: StoredEmbedding
    never_embedded: NeverEmbedded


async def _read_duplicate(
    conversation_repo: Any, key: TurnKey, user_id: str, msg_ts: datetime
) -> tuple[ConversationAppendOutput, _LiveTurn | None]:
    """The reply to a re-sent append or import of a msg_id that already landed, judged on
    the stored turn rather than the re-sent text, and that turn when it is live.

    A turn deleted or erased since answers "deleted", not stored. A live one answers
    "duplicate" with the vector it holds under the current embedder, checked before its
    role so a compaction summary reads indexed, then why it has none. The key's one row
    is this turn's vector unless `key_other_agent` says another agent's different turn
    wrote it."""
    with traced("ch.query.conversation_message_state"):
        message = await conversation_repo.message_state(
            key.org,
            key.namespace,
            key.agent,
            key.thread_id,
            key.msg_id,
            user_id=user_id,
            label_sets=key.label_sets,
        )
    if message is None or message.tombstoned:
        ts = msg_ts if message is None else to_naive_utc(message.ts)
        reply = ConversationAppendOutput(msg_id=key.msg_id, ts=ts, stored=False, reason="deleted")
        return reply, None
    with traced("ch.query.conversation_embedding_state"):
        embedding = await conversation_repo.embedding_state(
            key.org,
            key.namespace,
            key.agent,
            key.thread_id,
            key.msg_id,
            user_id=message.user_id,
            embedding_model=get_embedder().model_name,
            role=message.role,
            content_sha256=sha256_text(message.content),
            label_sets=key.label_sets,
        )
    never_embedded = await _never_embedded_reason(message.role, message.content)
    # A key another reader's copy holds answers as this turn's own row would.
    has_vector = (embedding.key_current > 0 and embedding.key_other_agent == 0) or (
        embedding.key_held > 0 and not never_embedded
    )
    reply = ConversationAppendOutput(
        msg_id=key.msg_id,
        ts=to_naive_utc(message.ts),
        reason="duplicate",
        indexed=has_vector,
        not_indexed=(
            ""
            if has_vector
            else (never_embedded or await _unindexed(key.org, embedding, message.ts))
        ),
    )
    return reply, _LiveTurn(message, embedding, never_embedded)


async def _unindexed(
    org: str, embedding: StoredEmbedding, ts: datetime
) -> Literal["pending", "embed_failed"]:
    """Why an embeddable live turn holds no vector: "embed_failed" when it has a row under
    the current embedder or a vector of another model (which a re-embed replaces, not the
    walk); otherwise as a new turn's answer says (`_after_answer_state`), its own store
    still due while it is younger than `STORE_GRACE_S`."""
    if embedding.version_ts is not None or embedding.key_any_vector:
        return "embed_failed"
    young = to_naive_utc(ts) > naive_utc_now() - timedelta(seconds=STORE_GRACE_S)
    return await _after_answer_state(org, ts, store_due=young)


async def _after_answer_state(
    org: str, ts: datetime, *, store_due: bool
) -> Literal["pending", "embed_failed"]:
    """What a turn stored at `ts` with no vector answers: `embed_failed` while `org`'s model
    calls are switched off, which fails its embed and which the repair walk passes over;
    otherwise `pending` while its own store after the answer may still land (`store_due`) or
    the repair walk is on and `ts` is inside its window, and `embed_failed` past both."""
    from server.settings import settings

    try:
        if await customer.switched_off(org):
            return "embed_failed"
    except customer.SwitchUnread:
        pass  # an unread switch holds the repair walk, which embeds the turn once it is read
    window = timedelta(seconds=settings.conversation_embed_repair_window_seconds)
    reached = to_naive_utc(ts) > naive_utc_now() - window
    if store_due or (settings.conversation_embed_repair_enabled and reached):
        return "pending"
    return "embed_failed"


async def namespace_recording_enabled(org: str, namespace: str) -> bool:
    """The namespace owner's Record conversations switch. Fails closed: a namespace
    with no stored answer is not recording."""
    from server.knowledge.store import conversations as conversation_repo

    return await conversation_repo.namespace_logging_enabled(org, namespace)


async def removed_turns(
    org: str, namespace: str, agent: str, thread_id: str, msg_ids: list[str]
) -> set[str]:
    """Those of `msg_ids` whose turn in `agent`'s thread `thread_id`, written by the
    caller (`my_writer_list` of `session_owner()`, the owner a replay carries), was
    removed and left its tombstone, so conversation.import stores it no more."""
    from server.knowledge.store import conversations as conversation_repo

    writers = await my_writer_list(org, session_owner())
    return await conversation_repo.removed_msg_ids(
        org, namespace, agent, thread_id, msg_ids, writers
    )


def _refuse_unreadable_metadata(metadata: dict[str, Any] | None) -> None:
    """A 422 naming `metadata` when ClickHouse's JSON functions cannot parse it (NaN, an
    infinity, a lone surrogate, a value deeper than 1024 levels): the titler could not add
    its mark without dropping the caller's keys."""
    if clickhouse_refuses(metadata):
        raise ValidationError(
            "metadata holds NaN, an infinity or a lone surrogate (half of a UTF-16 pair), "
            f"or a value deeper than {CLICKHOUSE_JSON_DEPTH} levels, which ClickHouse cannot "
            "read as JSON",
            field="metadata",
        )


async def handle_conversation_create(
    input: ConversationCreateInput,
) -> ConversationCreateOutput:
    """Open a thread container. Idempotent: re-creating an existing
    (org, namespace, thread_id) tuple replaces title/metadata/run_id
    (ReplacingMergeTree(updated_at); under the Postgres authority, the thread's head).

    A thread the caller's write reach leaves out (`_thread_hidden`) that holds a head or
    any writer's row is another member's: the call writes nothing and answers as the
    create of a fresh thread does, so it neither replaces that head nor tells the caller
    the thread exists. The call's refusals of its input come first, as for a fresh one."""
    from server.knowledge.store import conversations as conversation_repo

    _refuse_unreadable_metadata(input.metadata)
    if pg.enabled():
        return await _create_head(input)
    if await _held_by_others(input.org, input.namespace, input.thread_id):
        return ConversationCreateOutput(thread_id=input.thread_id, created_at=naive_utc_now())
    now = naive_utc_now()
    await conversation_repo.insert_thread(
        {
            "org": input.org,
            "namespace": input.namespace,
            "agent": input.agent,
            "thread_id": input.thread_id,
            "title": input.title,
            "metadata": json.dumps(input.metadata, sort_keys=True),
            "run_id": input.run_id,
            "user_id": input.user_id,
            "created_at": now,
            "updated_at": now,
        }
    )
    return ConversationCreateOutput(thread_id=input.thread_id, created_at=now)


async def _create_head(input: ConversationCreateInput) -> ConversationCreateOutput:
    """conversation.create under the Postgres authority: the thread's head, whose
    `created_at` is whole seconds."""
    fields = {
        "agent": input.agent,
        "title": input.title,
        "metadata": json.dumps(input.metadata, sort_keys=True),
        "run_id": input.run_id,
        "user_id": input.user_id,
    }
    pg_threads.check_create(input.org, input.namespace, input.thread_id, **fields)
    if await _held_by_others(input.org, input.namespace, input.thread_id):
        return ConversationCreateOutput(
            thread_id=input.thread_id, created_at=naive_utc_now_seconds()
        )
    head = await pg_threads.create(input.org, input.namespace, input.thread_id, **fields)
    return ConversationCreateOutput(
        thread_id=input.thread_id, created_at=to_naive_utc(head.created_at)
    )


async def _conversation_retention_days(org: str, namespace: str) -> int:
    """Effective conversation retention window in days (0 = no retention limit) of the
    turns stored under `namespace`, the one the retention sweep applies: a derived shadow
    has no namespace row, so its turns take the org's default, whatever their thread's
    namespace sets."""
    from server.identity.app.registration import namespace_retention_days
    from server.settings import settings

    ns_days = await namespace_retention_days(org, namespace)
    if ns_days > 0:
        return ns_days
    return max(0, int(settings.retention_conversations_days))


async def _insert_message_row(
    conversation_repo: Any,
    msg_row: Any,
    input: ConversationAppendInput,
    msg_id: str,
    *,
    once_per_identity: bool,
) -> None:
    """Append `msg_row`, rewriting without dedup if a stale ClickHouse window dropped it."""
    with traced("ch.insert.conversation", role=input.role):
        await conversation_repo.append(msg_row, once_per_identity=once_per_identity)
    if not once_per_identity:
        return
    with traced("ch.query.conversation_message_exists"):
        landed = await conversation_repo.message_exists(
            msg_row.org,
            msg_row.namespace,
            msg_row.agent,
            msg_row.thread_id,
            msg_id,
            label_sets=_copy_sets(msg_row),
        )
    if not landed:
        # The deduplication window still holds a block of this turn whose
        # rows were since erased, and dropped this one.
        note_budget_shape("rewrite")
        with traced("ch.insert.conversation", role=input.role):
            await conversation_repo.append(msg_row, once_per_identity=False)


def _copy_sets(msg: MessageInsert) -> tuple[int, ...] | None:
    """The label sets a write of turn `msg` judges its key's rows by (`TurnHome.label_sets`):
    in a derived shadow its own copy's, since another reader's copy under the same msg_id
    is not its to find, own or repair; None, every copy, in its thread's namespace."""
    return (msg.label_set_id,) if naming.is_shadow(msg.namespace) else None


def _raise_embedding_key_conflict(thread_id: str, msg_id: str) -> Any:
    from fastapi import HTTPException

    raise HTTPException(
        status_code=409,
        detail={
            "code": "EMBEDDING_KEY_CONFLICT",
            "message": (
                f"thread {thread_id!r} msg_id {msg_id!r} is already indexed by another agent; "
                "use a distinct thread_id or msg_id"
            ),
        },
    )


class _Stored(NamedTuple):
    """A store's reply, and whether it wrote the turn's embedding row: not for a turn
    deleted meanwhile, nor for a key another reader's copy holds in a derived shadow
    (`StoredEmbedding.key_held`), nor, for a store that guards one
    (`guard_existing_vector`), for a key that already holds a vector of this model or
    another owner's row."""

    reply: ConversationAppendOutput
    wrote: bool


async def _store_turn_embedding(
    conversation_repo: Any,
    msg_row: MessageInsert,
    embedded: EmbeddedTurn,
) -> _Stored:
    """Persist `embedded`, the vector of turn `msg_row`, under the thread lock unless the
    message was deleted mid-embed, and only where the key holds no vector of this model and
    no other owner's row."""
    lock = conversation_repo.saved_message_write_lock
    async with lock(msg_row.org, msg_row.namespace, msg_row.thread_id):
        return await _store_locked(
            conversation_repo,
            msg_row,
            embedded,
            guard_existing_vector=True,
            content_sha256=sha256_text(msg_row.content),
        )


async def _store_locked(
    conversation_repo: Any,
    msg_row: MessageInsert,
    embedded: EmbeddedTurn,
    *,
    guard_existing_vector: bool,
    content_sha256: str,
) -> _Stored:
    """`_store_turn_embedding` once its thread's lock is held; `content_sha256` is
    `sha256_text` of the turn's content, which the guard compares. In a derived shadow the
    key's rows are read whether or not the store guards one: a row written for this turn
    would replace the one another reader's copy holds there."""
    org, namespace, agent = msg_row.org, msg_row.namespace, msg_row.agent
    thread_id, msg_id, msg_ts = msg_row.thread_id, msg_row.msg_id, msg_row.ts
    assert msg_ts is not None, "a stored turn carries its own ts"
    sets = _copy_sets(msg_row)
    with traced("ch.query.conversation_message_exists"):
        live = await conversation_repo.message_exists(
            org, namespace, agent, thread_id, msg_id, live_only=True, label_sets=sets
        )
    if not live:
        await conversation_repo.tombstone_embedding_if_message_gone(
            org, namespace, agent, thread_id, msg_id, label_sets=sets
        )
        reply = ConversationAppendOutput(msg_id=msg_id, ts=msg_ts, stored=False, reason="deleted")
        return _Stored(reply, wrote=False)
    should_store = True
    has_vector = embedded.dim > 0
    if guard_existing_vector or sets is not None:
        with traced("ch.query.conversation_embedding_state"):
            existing = await conversation_repo.embedding_state(
                org,
                namespace,
                agent,
                thread_id,
                msg_id,
                user_id=msg_row.user_id,
                embedding_model=embedded.model,
                role=msg_row.role,
                content_sha256=content_sha256,
                label_sets=sets,
            )
        if guard_existing_vector and existing.key_other_agent > 0:
            _raise_embedding_key_conflict(thread_id, msg_id)
        if existing.key_held:
            # Another reader's copy holds the key's one row: none is written for this turn,
            # whose answer is the one its own row would give.
            should_store = False
        elif guard_existing_vector:
            should_store = (
                existing.current == 0 and existing.key_current == 0 and existing.key_foreign == 0
            )
            if not should_store:
                # A concurrent write stored this key's row first: report the vector it holds.
                has_vector = existing.key_current > 0
        if should_store and existing.key_version_ts is not None:
            ver = to_naive_utc(existing.key_version_ts)
            if to_naive_utc(msg_row.ts) < ver:
                msg_row = msg_row.model_copy(update={"ts": ver})
    # A save or unsave can finish while embedding runs. Read the live saved owner under the
    # lock before writing so we never resurrect an unsaved row.
    with traced("ch.query.conversation_saved_owner"):
        owner = await conversation_repo.saved_message_owner(
            org, namespace, agent, thread_id, msg_id, label_sets=sets
        )
    if msg_row.is_saved and owner is None:
        msg_row = msg_row.model_copy(update={"is_saved": False, "saved_at": None})
    if should_store:
        await _store_embedding(msg_row, embedded)
    if owner is not None:
        key = TurnKey(org, namespace, agent, thread_id, msg_id, sets)
        await _mark_saved(key, owner, tables=("loom.conversation_embeddings",))
        if pg.enabled():
            # The head's ts rises to this row's, so the retention walk keeps it while the
            # row lives; its publication changes nothing else, and the delivery pass lands
            # it if this send does not.
            held = await state_saves.claim(
                key.org,
                key.namespace,
                (key.thread_id, key.agent, key.msg_id),
                ts=msg_row.ts or msg_ts,
                user_id=owner,
            )
            with contextlib.suppress(PublicationPending):
                await state_publish.send(held or [])
    reply = ConversationAppendOutput(
        msg_id=msg_id,
        ts=msg_ts,
        indexed=has_vector,
        not_indexed="" if has_vector else "embed_failed",
    )
    return _Stored(reply, wrote=should_store)


async def _replay_import_turn(
    conversation_repo: Any,
    key: TurnKey,
    user_id: str,
    msg_ts: datetime,
    *,
    now: datetime,
    retention_days: int | None = None,
) -> ConversationAppendOutput:
    """Finish any missing embedding when a turn already landed (an import cancelled between
    message insert and embedding write, an append whose embedding did not land after its
    answer), using stored content and ownership while preserving deletion, retention, and
    sensitivity checks."""
    reply, owed = await _owed_vector(
        conversation_repo, key, user_id, msg_ts, now=now, retention_days=retention_days
    )
    if owed is None:
        return reply
    out = (await _embed_and_store(conversation_repo, key, owed)).reply
    if not out.stored:
        return out
    return out.model_copy(update={"reason": "duplicate"})


async def _owed_vector(
    conversation_repo: Any,
    key: TurnKey,
    user_id: str,
    msg_ts: datetime,
    *,
    now: datetime,
    retention_days: int | None = None,
) -> tuple[ConversationAppendOutput, StoredMessage | None]:
    """The reply to a re-sent turn (`_read_duplicate`), and the stored turn when it still
    owes its vector: live, of a kind that is embedded (not high, system or tool), inside
    retention, and with no vector of this model and no other owner's row under its key."""
    reply, live = await _read_duplicate(conversation_repo, key, user_id, msg_ts)
    if live is None or live.never_embedded:
        return reply, None
    stored, emb = live.message, live.embedding
    if retention_days is None:
        retention_days = await _conversation_retention_days(key.org, key.namespace)
    if retention_days > 0 and to_naive_utc(stored.ts) < now - timedelta(days=retention_days):
        # Retention removes this turn, so a missing vector is not finished: no embedding
        # row may outlive the turn.
        return reply, None
    if emb.key_other_agent > 0:
        _raise_embedding_key_conflict(key.thread_id, key.msg_id)
    if emb.current > 0 or emb.key_current > 0 or emb.key_foreign > 0 or emb.key_held > 0:
        # The key already has its row; the reply says whether it holds a vector.
        return reply, None
    return reply, stored


async def _embed_and_store(
    conversation_repo: Any, key: TurnKey, stored: StoredMessage, *, hold: bool = False
) -> _Stored:
    """Embed the stored turn `stored` and store its row (`_store_turn_embedding`); `hold` as
    `_embed_turns` takes it."""
    embedded = await _embed_turn(
        stored.content,
        org=key.org,
        namespace=key.namespace,
        thread_id=key.thread_id,
        msg_id=key.msg_id,
        hold=hold,
    )
    stored_ts = to_naive_utc(stored.ts)
    replay_row = conversation_repo.MessageInsert(
        org=key.org,
        namespace=key.namespace,
        agent=key.agent,
        thread_id=key.thread_id,
        msg_id=key.msg_id,
        role=stored.role,
        content=stored.content,
        user_id=stored.user_id,
        run_id=stored.run_id,
        is_saved=stored.saved_at is not None,
        saved_at=stored.saved_at,
        ts=stored_ts,
        writer=stored.writer,
        label_set_id=stored.label_set_id,
    )
    return await _store_turn_embedding(conversation_repo, replay_row, embedded)


def _resolve_append_ts(ts: datetime | None, now: datetime) -> datetime:
    """A turn's stored time: `now` for a live append, an import's own stamp unchanged.
    Each turn of an import may reach a different replica, so clamping to the receiving
    replica's clock could reverse adjacent turns; a stamp later than now by more than
    the clock margin is refused instead."""
    if ts is None:
        return now
    msg_ts = to_naive_utc(ts)  # the input model refuses a stamp outside the UTC range
    if msg_ts > now + timedelta(seconds=CLOCK_MARGIN_S):
        raise ValidationError(
            "ts is later than the server's clock; send the time the turn happened, at or before now"
        )
    return msg_ts


async def _turn_label(
    org: str, namespace: str, op: str, *, user_id: str, requested: Outcome
) -> tuple[LabelSet | None, str]:
    """The label of a turn the request writes into `namespace` by `op` (`labels.turn_label`)
    and the user the turn is stored under: a kept turn's person by their login handle
    (`labels.person_user`), so a user erasure under that handle reaches it, else
    `user_id`. None and `user_id` for a turn no item attributes. Not recorded yet: the
    caller records it (`_record_label`) right before the turn's row is written, once
    nothing refuses the turn. Raises as those do."""
    ctx = labels.WriteContext.current(org, namespace, op, user_id=user_id, requested=requested)
    label = await labels.turn_label(ctx)
    if label is None:
        return None, user_id
    if person := await labels.person_user(ctx, label, user_id):
        user_id, label = person, labels.stored_under(label, person)
    return label, user_id


async def _record_label(org: str, namespace: str, label: LabelSet | None) -> None:
    """Record the label set and items of `label` (`labels.record_write`) before a turn of it
    is written; nothing for a turn no item attributes."""
    if label is not None:
        await labels.record_write(org, namespace, label, actor=writer_actor())


def _turn_home(namespace: str, label: LabelSet | None) -> TurnHome:
    """Where a new turn of `label` written into `namespace` is stored: the namespace's
    derived shadow, under the label's set, for a turn drawn from per-item reads
    (`labels.store_namespace`)."""
    from server.knowledge.store.conversations import TurnHome

    if label is None or (home := labels.store_namespace(namespace, label)) == namespace:
        return TurnHome(namespace)
    return TurnHome(home, (label.label_set_id,))


def _key(org: str, home: TurnHome, agent: str, thread_id: str, msg_id: str) -> TurnKey:
    """The turn `msg_id` of a thread where `home` holds it."""
    return TurnKey(org, home.namespace, agent, thread_id, msg_id, home.label_sets)


def _turn_columns(label: LabelSet | None) -> dict[str, Any]:
    """The label columns of a turn's row: its label's entries and set id, none for a turn
    no item attributes."""
    if label is None:
        return {}
    return {"input_namespaces": label.entries, "label_set_id": label.label_set_id}


def _outcome(label: LabelSet) -> dict[str, Any]:
    """The answer parts of a turn stored with `label`: its per-item outcome
    (`labels.per_item_fields`) and `applied`, as a stored memory answers them."""
    return {"applied": labels.per_item_applied([label]), **labels.per_item_fields(label)}


def _with_outcome(
    out: ConversationAppendOutput, label: LabelSet | None
) -> ConversationAppendOutput:
    """`out` with the per-item outcome of the turn it wrote; a turn not written this call
    answers none."""
    if label is None or not out.stored or out.reason:
        return out
    return out.model_copy(update=_outcome(label))


async def _existing_turn(
    repo: Any, body: ConversationAppendInput, msg_id: str, writer: str, expected: TurnHome | None
) -> TurnHome | None:
    if expected is None:
        home: TurnHome | None = await repo.message_home(
            body.org, body.namespace, body.agent, body.thread_id, msg_id, writer=writer
        )
        return home
    # A transfer has no reader identity. Only the exact restricted copy,
    # including a tombstone, can satisfy its retry.
    if await repo.message_exists(
        body.org,
        expected.namespace,
        body.agent,
        body.thread_id,
        msg_id,
        label_sets=expected.label_sets,
    ):
        return expected
    return None


async def _append_turn(
    input: ConversationAppendInput,
    *,
    op: str,
    ts: datetime | None = None,
    source_class: str = "",
    once_per_identity: bool = False,
    saved_at: datetime | None = None,
    mapped_writer: str | None = None,
    imported_label: LabelSet | None = None,
) -> ConversationAppendOutput:
    """Shared implementation for `conversation.append` and `conversation.import` (`op`). A
    turn is addressed by its msg_id in its thread's namespace and that namespace's derived
    shadow alike (`message_home`), looked up before its label: a re-sent one is found
    wherever it was stored and writes nothing, so it records no label set and meets none
    of a label's refusals. A new one drawn from per-item reads is stored in the shadow with
    its label (`_turn_label`)."""
    from server.knowledge.store import conversations as conversation_repo

    now = naive_utc_now()
    msg_ts = _resolve_append_ts(ts, now)

    msg_id = (
        input.msg_id
        or hashlib.sha256(f"{input.thread_id}|{input.role}|{input.content}".encode()).hexdigest()[
            :32
        ]
    )

    with traced("ch.query.conversation_logging_enabled"):
        logging_on = await conversation_repo.namespace_logging_enabled(input.org, input.namespace)
    if not logging_on:
        return ConversationAppendOutput(
            msg_id=msg_id, ts=msg_ts, stored=False, reason="logging_disabled"
        )

    retention_days: int | None = None
    expired = False
    if ts is not None:
        retention_days = await _conversation_retention_days(input.org, input.namespace)
        expired = retention_days > 0 and msg_ts < now - timedelta(days=retention_days)

    writer = session_owner() if mapped_writer is None else mapped_writer
    expected = _turn_home(input.namespace, imported_label) if imported_label else None
    with traced("ch.query.conversation_message_exists"):
        found = await _existing_turn(conversation_repo, input, msg_id, writer, expected)
    if found is not None:
        key = _key(input.org, found, input.agent, input.thread_id, msg_id)
        if once_per_identity:
            # The window read above is the namespace's; a turn its shadow holds reads its own.
            home_days = retention_days if found.namespace == input.namespace else None
            return await _replay_import_turn(
                conversation_repo,
                key,
                input.user_id,
                msg_ts,
                now=now,
                retention_days=home_days,
            )
        # A re-sent append writes nothing and repairs nothing; it answers at this call's
        # time.
        reply, _ = await _read_duplicate(conversation_repo, key, input.user_id, msg_ts)
        return reply.model_copy(update={"ts": msg_ts})
    if expired:
        return ConversationAppendOutput(msg_id=msg_id, ts=msg_ts, stored=False, reason="deleted")

    label: LabelSet | None
    if imported_label is not None:
        label, user_id = imported_label, input.user_id
    else:
        label, user_id = await _turn_label(
            input.org,
            input.namespace,
            op,
            user_id=input.user_id,
            requested=input.per_item_outcome,
        )
    home = _turn_home(input.namespace, label).namespace
    if ts is not None and home != input.namespace:
        # Stored in the shadow, the turn is held to the window the sweep applies there as
        # well as to its namespace's, before its label is recorded.
        retention_days = await _conversation_retention_days(input.org, home)
        if retention_days > 0 and msg_ts < now - timedelta(days=retention_days):
            return ConversationAppendOutput(
                msg_id=msg_id, ts=msg_ts, stored=False, reason="deleted"
            )
    # A mapped writer marks a stored turn that an instance transfer moves: its text stays.
    if mapped_writer is None:
        # Derive the id from the original turn. Different images can have the same header.
        try:
            content = await asyncio.to_thread(elide_data_uris, input.content)
        except SensitivityChange as exc:
            raise ValidationError(SENSITIVITY_CHANGE) from exc
        input = input.model_copy(update={"content": content})
    never_embedded = await _never_embedded_reason(input.role, input.content)
    meta = dict(input.metadata)
    if source_class:
        meta["source_class"] = source_class

    msg_row = conversation_repo.MessageInsert(
        org=input.org,
        namespace=home,
        agent=input.agent,
        thread_id=input.thread_id,
        msg_id=msg_id,
        role=input.role,
        content=input.content,
        reasoning=input.reasoning,
        user_id=user_id,
        run_id=input.run_id,
        metadata=json.dumps(meta, sort_keys=True),
        tokens=input.tokens,
        ts=msg_ts,
        writer=writer,
        is_saved=saved_at is not None,
        saved_at=saved_at,
        **_turn_columns(label),
    )
    out = await _store_turn(
        conversation_repo,
        input,
        msg_row,
        label,
        never_embedded=never_embedded,
        retention_days=retention_days,
        now=now,
        once_per_identity=once_per_identity,
        expected=expected,
    )
    return _with_outcome(out, label)


async def _store_turn(
    conversation_repo: Any,
    input: ConversationAppendInput,
    msg_row: MessageInsert,
    label: LabelSet | None,
    *,
    never_embedded: NeverEmbedded,
    retention_days: int | None,
    now: datetime,
    once_per_identity: bool,
    expected: TurnHome | None = None,
) -> ConversationAppendOutput:
    """`_append_turn` once its row is built for a msg_id the request found under neither
    name of its thread's namespace: `label` recorded right before the row is written
    (`_record_label`), then its vector. An import looks again under the thread lock, so two
    concurrent callers cannot both find it absent and both write it, and finishes the turn
    stored meanwhile instead. A turn whose key another reader's copy holds in a derived
    shadow (`StoredEmbedding.key_held`) sends its text to no embedder and answers as any
    new turn does: an append `pending`, as if its vector were queued, and an import
    `indexed`, so the answer shows nothing of that copy."""
    org, agent, thread_id = msg_row.org, msg_row.agent, msg_row.thread_id
    msg_id, msg_ts, user_id = msg_row.msg_id, msg_row.ts, msg_row.user_id
    assert msg_ts is not None, "an appended turn carries its own ts"
    if not once_per_identity:
        await _record_label(org, input.namespace, label)
        await _insert_message_row(
            conversation_repo, msg_row, input, msg_id, once_per_identity=False
        )
        if never_embedded:
            return ConversationAppendOutput(msg_id=msg_id, ts=msg_ts, not_indexed=never_embedded)
        # The answer waits for the message row alone; its vector follows it. A turn whose
        # key's one row is another reader's copy's takes none and answers as one whose
        # vector is queued.
        held = await _vector_held(conversation_repo, msg_row)
        queued = held or _embed_after_answer(conversation_repo, msg_row)
        state = await _after_answer_state(org, msg_ts, store_due=queued)
        return ConversationAppendOutput(msg_id=msg_id, ts=msg_ts, not_indexed=state)
    held = False
    async with conversation_repo.saved_message_write_lock(org, input.namespace, thread_id):
        with traced("ch.query.conversation_message_exists"):
            found = await _existing_turn(conversation_repo, input, msg_id, msg_row.writer, expected)
        if found is None:
            if not never_embedded:
                with traced("ch.query.conversation_embedding_state"):
                    existing_emb = await conversation_repo.embedding_state(
                        org,
                        msg_row.namespace,
                        agent,
                        thread_id,
                        msg_id,
                        user_id=user_id,
                        embedding_model=get_embedder().model_name,
                        role=input.role,
                        content_sha256=sha256_text(input.content),
                        label_sets=_copy_sets(msg_row),
                    )
                # Decided under the thread lock, before this turn is written: a peer's
                # different turn whose vector is still on its way counts.
                if existing_emb.key_other_agent > 0 or existing_emb.key_other_turn > 0:
                    _raise_embedding_key_conflict(thread_id, msg_id)
                held = existing_emb.key_held > 0
            if expected is not None and label is not None:
                # A transferred label names items that have not yet landed locally.
                await labels.record_items(org, label, counted=False)
            await _record_label(org, input.namespace, label)
            await _insert_message_row(
                conversation_repo, msg_row, input, msg_id, once_per_identity=True
            )
    if found is not None:
        # `retention_days` is the window of the name the row was built for; a turn found
        # under the other name reads its own.
        home_days = retention_days if found.namespace == msg_row.namespace else None
        return await _replay_import_turn(
            conversation_repo,
            _key(org, found, agent, thread_id, msg_id),
            input.user_id,
            msg_ts,
            now=now,
            retention_days=home_days,
        )
    if never_embedded:
        return ConversationAppendOutput(msg_id=msg_id, ts=msg_ts, not_indexed=never_embedded)
    if held:
        return ConversationAppendOutput(msg_id=msg_id, ts=msg_ts, indexed=True)
    embedded = await _embed_turn(
        input.content,
        org=org,
        namespace=msg_row.namespace,
        thread_id=thread_id,
        msg_id=msg_id,
    )
    return (await _store_turn_embedding(conversation_repo, msg_row, embedded)).reply


async def _vector_held(conversation_repo: Any, msg_row: MessageInsert) -> bool:
    """Whether another reader's copy holds the key of `msg_row`, a turn just appended to a
    derived shadow (`vector_held`); False, without a read, for a turn of a namespace."""
    sets = _copy_sets(msg_row)
    if sets is None:
        return False
    with traced("ch.query.conversation_vector_held"):
        return bool(
            await conversation_repo.vector_held(
                msg_row.org,
                msg_row.namespace,
                msg_row.thread_id,
                msg_row.msg_id,
                embedding_model=get_embedder().model_name,
                label_sets=sets,
            )
        )


# not a setting: how many times a thread's stores after the answer take its lock, each
# waiting the lock's own wait (`LOCK_WAIT_S` of the conversation store), before they leave
# their turns to the repair walk; no caller waits for them
_STORE_LOCK_TAKES = 4
# not a setting: the turns of one thread embedded together and stored under one take of its
# lock; a turn's store sends about four statements, so a take holds the lock a few seconds
# on a remote ClickHouse, and the lock is free while the next batch is embedded, where a
# save, unsave or delete waiting on it can take it
_STORE_BATCH = 10
# not a setting: the turns this process holds for their vectors after the answer, over every
# thread; a turn past it is left to the repair walk
_QUEUED_MAX = 1_000
# not a setting: how long after its first turn a thread's queue takes more; a later turn
# starts a queue of its own, so no task carries a long run of turns on its first request's
# context and write deadline
_QUEUE_JOIN_S = 30.0
# not a setting: the age by which a turn's own store after the answer has usually landed;
# the repair walk takes a turn older than this, and a turn this young with no embedding row
# answers `pending` while its org's model calls are on, whether the walk runs or not
STORE_GRACE_S = 300


class _Queued(NamedTuple):
    """An appended turn waiting for its vector: its row, holding no more of its text than
    the embed reads (`EMBEDDED_EXCERPT_CHARS`), and `sha256_text` of its whole content,
    which the store of a failed embed compares."""

    row: MessageInsert
    content_sha256: str


@dataclass(eq=False)
class _ThreadQueue:
    """The turns of one thread waiting for their vectors, when its first was queued
    (`time.monotonic`), and the task storing them."""

    turns: list[_Queued]
    started: float = field(default_factory=time.monotonic)
    task: asyncio.Task[Any] | None = None


# The queue a turn may join: its thread's, for the identity its model call names, since one
# call carries one identity (`customer.attribution`).
_joinable: dict[tuple[str, str, str, customer.Attribution], _ThreadQueue] = {}
# Every queue whose task has not ended, which `_QUEUED_MAX` counts.
_live: set[_ThreadQueue] = set()
# The turns `_QUEUED_MAX` turned away, logged at most once a minute.
_turned_away = LogEvery(60.0)


def _not_stored(row: MessageInsert, why: str) -> None:
    """The line of a turn whose vector after the answer was not stored."""
    log.warning(
        "conversation turn (org=%s ns=%s thread=%s msg=%s): its vector was not stored: %s",
        row.org,
        row.namespace,
        row.thread_id,
        row.msg_id,
        why,
    )


def _embed_after_answer(conversation_repo: Any, msg_row: MessageInsert) -> bool:
    """Queue an appended turn for its vector after the answer; whether it was queued. One
    task a queue (`after_write.schedule`) embeds its turns `_STORE_BATCH` at a time, one
    provider call a batch, and stores each batch under one take of the thread's lock, so a
    burst of turns on one thread takes the lock once a batch, not once a turn; a turn joins
    its thread's queue for `_QUEUE_JOIN_S` after the queue's first. A turn whose vector does
    not land, one past `_QUEUED_MAX` included, is left to the repair walk
    (`server.knowledge.workers.conversation_embed_repair`)."""
    if _queued() >= _QUEUED_MAX:
        if (since := _turned_away.count("turned_away")) is not None:
            turned_away = since["turned_away"]
            _not_stored(
                msg_row,
                f"{_QUEUED_MAX} turns queued; {turned_away} turned away since the last line",
            )
        return False
    excerpt = msg_row.content[:EMBEDDED_EXCERPT_CHARS]
    turn = _Queued(
        msg_row.model_copy(update={"content": excerpt, "reasoning": "", "metadata": "{}"}),
        sha256_text(msg_row.content),
    )
    key = (msg_row.org, msg_row.namespace, msg_row.thread_id, customer.attribution())
    queue = _joinable.get(key)
    if queue is not None and _draining(queue) and time.monotonic() - queue.started < _QUEUE_JOIN_S:
        queue.turns.append(turn)
        return True
    queue = _ThreadQueue([turn])
    _joinable[key] = queue
    _live.add(queue)
    queue.task = after_write.schedule(
        _store_queued(conversation_repo, key, queue), name="loom-conversation-embed"
    )
    return True


def _draining(queue: _ThreadQueue) -> bool:
    """Whether `queue`'s task is still running on this loop, so a turn it is given is
    stored."""
    task = queue.task
    return task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()


def _queued() -> int:
    return sum(len(q.turns) for q in _live if _draining(q))


async def _store_queued(
    conversation_repo: Any, key: tuple[str, str, str, customer.Attribution], queue: _ThreadQueue
) -> None:
    """Embed `queue`'s turns, a batch in one provider call, and store each batch, until the
    queue is empty."""
    org, namespace, thread_id, _ = key
    thread = (org, namespace, thread_id)
    try:
        while queue.turns:
            # A batch stays queued until it is stored, so `_QUEUED_MAX` counts it.
            batch = queue.turns[:_STORE_BATCH]
            embedded = await _embed_turns(
                [turn.row.content for turn in batch],
                org=org,
                namespace=namespace,
                thread_id=thread_id,
                msg_ids=[turn.row.msg_id for turn in batch],
            )
            await _store_batch(conversation_repo, thread, list(zip(batch, embedded, strict=True)))
            del queue.turns[: len(batch)]
    finally:
        if queue.turns:  # the task stopped early: the repair walk stores the rest
            log.warning(
                "conversation thread (org=%s ns=%s thread=%s): %d turn(s) left without a "
                "vector: the task stopped",
                org,
                namespace,
                thread_id,
                len(queue.turns),
            )
        _live.discard(queue)
        if _joinable.get(key) is queue:
            del _joinable[key]


async def _store_batch(
    conversation_repo: Any,
    thread: tuple[str, str, str],
    batch: list[tuple[_Queued, EmbeddedTurn]],
) -> None:
    """Store `batch`'s vectors under one take of the thread's lock, taken again while it
    stays busy; a retake after a lost lease rewrites what the lost take wrote, which the
    table's replacing key keeps once. A failed embed's row is stored only where no vector is
    (`guard_existing_vector`), so it never replaces one the repair walk stored meanwhile; a
    vector needs no such read outside a derived shadow (`_store_locked`). One turn's failure
    leaves the others to store; a lock still busy after the last take, or one that fails
    otherwise, leaves the batch to the repair walk."""
    for take in range(1, _STORE_LOCK_TAKES + 1):
        try:
            async with conversation_repo.saved_message_write_lock(*thread):
                for (row, content_sha256), embedded in batch:
                    try:
                        await _store_locked(
                            conversation_repo,
                            row,
                            embedded,
                            guard_existing_vector=embedded.dim == 0,
                            content_sha256=content_sha256,
                        )
                    except Exception as e:  # noqa: BLE001 — one turn's failure leaves the rest
                        _not_stored(row, error_summary(e))
            return
        except Exception as e:  # noqa: BLE001 — the lock failed: the repair walk embeds the batch
            if isinstance(e, conversation_repo.ThreadLockBusy) and take < _STORE_LOCK_TAKES:
                continue
            for (row, _), _ in batch:
                _not_stored(row, error_summary(e))
            return


async def finish_turn_embedding(key: TurnKey) -> TurnEmbedding:
    """Embed a stored turn that holds no vector row under the current embedder, as a
    replayed import does (`_replay_import_turn`): `embedded` when it stored the turn's
    vector, `failed` when it stored a failed embed's row, and `left` when it stored nothing
    (the turn deleted, expired or never embedded, or its key given a vector or another
    owner's row meanwhile, before or during the embed). The repair walk's entry point: an
    embed failure that is not the turn's own is raised (`EMBED_HOLDS`), not stored, and so
    is ErasureUnfinished, read before the embed spends a call whose vector the store would
    refuse (`erasure_hold`)."""
    from server.knowledge.store import conversations as conversation_repo

    now = naive_utc_now()
    _, owed = await _owed_vector(conversation_repo, key, user_id=SENTINEL, msg_ts=now, now=now)
    if owed is None:
        return "left"
    await erasure_hold.hold(
        key.org, key.namespace, what="A conversation turn's vector", sessions=(key.thread_id,)
    )
    done = await _embed_and_store(conversation_repo, key, owed, hold=True)
    if not done.wrote:
        return "left"
    return "embedded" if done.reply.indexed else "failed"


async def handle_conversation_append(
    input: ConversationAppendInput,
) -> ConversationAppendOutput:
    """Insert one message row and answer; its vector is stored after the answer
    (`_embed_after_answer`)."""
    return await _append_turn(input, op="conversation.append")


async def handle_conversation_import(
    input: ConversationImportInput,
) -> ConversationAppendOutput:
    """Import one historical turn with explicit timestamp, retention check, and provenance."""
    return await import_turn(input)


async def import_turn(
    input: ConversationImportInput,
    *,
    saved_at: datetime | None = None,
    mapped_writer: str | None = None,
    imported_label: LabelSet | None = None,
) -> ConversationAppendOutput:
    """Only a verified instance transfer supplies a saved flag and a mapped owner.
    Apply both on the first insert. A retry must respect a later unsave."""
    if imported_label is not None and (not imported_label.items or not imported_label.item_set_id):
        raise ValueError("a mirrored turn needs its item set")
    return await _append_turn(
        input,
        op="conversation.import",
        ts=input.ts,
        source_class="imported",
        once_per_identity=True,
        saved_at=saved_at,
        mapped_writer=mapped_writer,
        imported_label=imported_label,
    )


class EmbeddedTurn(NamedTuple):
    """One turn's embed: the text embedded, its vector, the model that built it, the error
    when it failed (no vector, `dim` 0), and whether, under `hold`, the failure is the
    text's own (`_held_by`), which is not tried again (`own`)."""

    excerpt: str
    vector: list[float]
    dim: int
    model: str
    error: str
    own: bool = False


async def _embed_turn(
    content: str,
    *,
    org: str,
    namespace: str,
    thread_id: str,
    msg_id: str,
    hold: bool = False,
) -> EmbeddedTurn:
    """Embed one turn as `_embed_turns` does."""
    (embedded,) = await _embed_turns(
        [content], org=org, namespace=namespace, thread_id=thread_id, msg_ids=[msg_id], hold=hold
    )
    return embedded


# The failures an embed with `hold` (the repair walk's) raises rather than store a failed
# row: the walk stops on the turn, passes its org over (model calls switched off), or leaves
# its identity or org for a later pass (`conversation_embed_repair._embed_once`).
EMBED_HOLDS: tuple[type[Exception], ...] = (
    ProviderUnavailableError,
    ProviderRefusedError,
    CredentialsRefused,
    EgressRefused,
    GatewayRequiredError,
    *customer.HOLDS,
)


async def _held_by(e: Exception, embedder: Any) -> Exception | None:
    """None when the turns' own texts are the cause of the embed's failure `e`: the embedder
    refused one as too long, or the provider refused a text (`refused_text`) or did not
    answer the call after its retries (one text can draw a 5xx or a timeout every time), and
    then embeds a probe. Otherwise the failure to raise in its place: the probe's
    (`_probe`), or `e` as every call meets it (`_hold`), with no probe for a provider
    shedding calls (`_shedding`)."""
    if isinstance(e, EmbedderInputTooLarge):
        return None
    if not _shedding(e) and (refused_text(e) or isinstance(e, ProviderUnavailableError)):
        return await _probe(embedder)
    return _hold(e)


def _shedding(e: Exception) -> bool:
    """Whether `e` says the provider is shedding calls: past this server's retry share
    (`RetryBudgetExhaustedError`) or rate limited (a 429 after the retries). A probe it
    answers then says nothing of the texts."""
    status = getattr(getattr(last_failure(e), "response", None), "status_code", None)
    return isinstance(e, RetryBudgetExhaustedError) or status == 429


async def _probe(embedder: Any) -> Exception | None:
    """None when the provider embeds the probe (`send_probe`): the texts of the call it
    failed were the cause. Otherwise the probe's failure as every call meets it (`_hold`)."""
    try:
        await send_probe(embedder)
    except Exception as e:  # noqa: BLE001 — a failed probe says nothing of the texts
        return _hold(e)
    return None


def _hold(e: Exception) -> Exception:
    """`e` as a failure every turn of a call meets, one of `EMBED_HOLDS`: a refused key
    (`refused_key`), any other refusal of the deployment's key, model or account
    (`provider_refusal`), `e` itself when it is one, or, for any other failure (a 401 for
    the bearer mode's workload token, whose next call reads the token again; an answer with
    no vector), the embedder unavailable."""
    if refused := refused_key(e):
        return CredentialsRefused(refused)
    if isinstance(e, ConfigurationRefused):
        return provider_refusal(e)
    if isinstance(e, EMBED_HOLDS):
        return e
    # Named by its status or type alone: a provider's message can quote part of the key.
    status = getattr(getattr(e, "response", None), "status_code", None)
    what = f"HTTP {status}" if status else type(e).__name__
    return ProviderUnavailableError(f"the embedder failed: {what}")


async def _embed_turns(
    contents: list[str],
    *,
    org: str,
    namespace: str,
    thread_id: str,
    msg_ids: list[str],
    hold: bool = False,
) -> list[EmbeddedTurn]:
    """Embed each of one thread's turns, up to its first `EMBEDDED_EXCERPT_CHARS`
    characters, in one provider call. Fail-open: a failed call returns its turns with no
    vector and the error, except that `hold` raises a failure that is not the turns' own
    (`_held_by`), and a batch failed for the turns' own cause is embedded a turn at a time.
    The caller checks `reads_high` first: a turn that reads as high is never embedded."""
    embedder = get_embedder()
    excerpts = [content[:EMBEDDED_EXCERPT_CHARS] for content in contents]
    try:
        with traced(
            "embed.compute.conversation",
            model=embedder.model_name,
            turns=len(excerpts),
            excerpt_len=sum(len(excerpt) for excerpt in excerpts),
        ):
            vectors = await document_vectors(
                embedder, excerpts, path="conversation", stored=Stored(org, namespace)
            )
    except Exception as e:
        # A failed embed is returned to the caller, not raised, unless `hold` lets it out.
        # Telling whose failure it is can cost a probe, sent only where the answer changes
        # what happens: a held embed, or a batch that may be split.
        held = None
        if hold or len(contents) > 1:
            held = await _held_by(e, embedder)
        if hold and held is e:
            raise
        if hold and held is not None:
            raise held from None
        if len(contents) > 1 and held is None:
            # One input the provider refuses or never answers fails the whole call: alone,
            # it fails only itself.
            return [
                await _embed_turn(
                    content,
                    org=org,
                    namespace=namespace,
                    thread_id=thread_id,
                    msg_id=msg_id,
                    hold=hold,
                )
                for content, msg_id in zip(contents, msg_ids, strict=True)
            ]
        log.warning(
            "conversation embed failed (org=%s ns=%s thread=%s msgs=%s): %s",
            org,
            namespace,
            thread_id,
            ",".join(msg_ids),
            e,
        )
        error = f"{type(e).__name__}: {e}"
        # Under `hold` a failure every turn would meet was raised and a batch split above:
        # this failure is the one turn's own.
        return [
            EmbeddedTurn(excerpt, [], 0, embedder.model_name, error, own=hold)
            for excerpt in excerpts
        ]
    return [
        EmbeddedTurn(excerpt, vector, embedder.dim, embedder.model_name, "")
        for excerpt, vector in zip(excerpts, vectors, strict=True)
    ]


async def _store_embedding(msg: MessageInsert, embedded: EmbeddedTurn) -> None:
    """Store the embedding row of message `msg` from an `EmbeddedTurn`, with the message's
    identity, user, writer, saved flag and `ts`, then re-check the message
    (`tombstone_embedding_if_message_gone`). A failed embed is stored too, with the
    dead-letter columns recording the error."""
    assert msg.ts is not None, "an embedded message carries its own ts"
    from server.knowledge.store import conversations as conversation_repo

    embedding_row: ConversationEmbeddingRow = {
        "org": msg.org,
        "namespace": msg.namespace,
        "agent": msg.agent,
        "thread_id": msg.thread_id,
        "msg_id": msg.msg_id,
        "role": msg.role,
        # The text the vector was built from, which a re-embed starts from again.
        "content_excerpt": embedded.excerpt,
        "embedding_model": embedded.model,
        "embedding_dim": embedded.dim,
        "embedding": embedded.vector,
        "user_id": msg.user_id,
        "run_id": msg.run_id,
        # Neither a vector nor a failure its text caused is tried again (`turns_to_embed`).
        "embed_attempts": 1 if embedded.dim > 0 or embedded.own else 0,
        "embed_last_error": embedded.error,
        "embed_failed_at": naive_utc_now() if embedded.error else None,
        "is_saved": msg.is_saved,
        "saved_at": msg.saved_at,
        "ts": msg.ts,
        "writer": msg.writer,
    }
    if msg.label_set_id:
        # A turn its thread's derived shadow holds: its vector is read under its label.
        embedding_row["label_set_id"] = msg.label_set_id
    with traced("ch.insert.conversation_embedding", embedded=embedded.dim > 0):
        await conversation_repo.insert_embedding(embedding_row)
    await conversation_repo.tombstone_embedding_if_message_gone(
        msg.org, msg.namespace, msg.agent, msg.thread_id, msg.msg_id, label_sets=_copy_sets(msg)
    )


@dataclass(frozen=True)
class TurnKey:
    """One stored turn: its thread and message under the agent that wrote it, and in a
    derived shadow the label sets of the copies the request addresses
    (`TurnHome.label_sets`; None: every copy)."""

    org: str
    namespace: str
    agent: str
    thread_id: str
    msg_id: str
    label_sets: tuple[int, ...] | None = None


async def _mark_saved(key: TurnKey, user_id: str, *, tables: tuple[str, ...]) -> None:
    from server.knowledge.store import conversations as conversation_repo

    for table in tables:
        with traced("ch.mutate.conversation_mark_saved", table=table):
            await conversation_repo.mark_message_saved(
                table,
                key.org,
                key.namespace,
                key.agent,
                key.thread_id,
                key.msg_id,
                user_id=user_id,
                label_sets=key.label_sets,
            )


async def handle_conversation_save_message(
    input: ConversationSaveMessageInput,
) -> ConversationSaveMessageOutput:
    """Persist one user's explicit search opt-in without enabling transcript capture.

    Under the Postgres authority the message's head takes the save, published before the
    answer: a publication that has not landed answers PUBLICATION_PENDING once the
    embedding rows are written, and so does a replay until it lands.

    The turn is addressed in its thread's namespace and that namespace's derived shadow
    alike (`message_home`). A save that writes a turn not stored yet stores it as an
    append does: drawn from per-item reads, in the shadow with its label (`_turn_label`),
    answering its outcome. The label is computed for every turn the save writes: before the
    thread lock for a turn found under neither name, and under it for one gone since that
    first look (unsaved or erased meanwhile)."""
    from server.knowledge.store import conversations as conversation_repo

    org, namespace = input.org, input.namespace
    head_key = (input.conversation_id, input.agent, input.message_id)
    labelled: tuple[LabelSet | None, str] | None = None
    if await _saved_turn_home(input) is None:
        labelled = await _saved_turn_label(input)
    async with conversation_repo.saved_message_write_lock(org, namespace, input.conversation_id):
        found = await _saved_turn_home(input)
        if found is not None:
            # Stored meanwhile, or before: the save writes no turn of its own.
            label, user_id = None, input.user_id
        else:
            if labelled is None:
                # Found by the first look and gone since (unsaved or erased meanwhile): the
                # save stores the turn, so it takes its label now.
                labelled = await _saved_turn_label(input)
            label, user_id = labelled
        home = found or _turn_home(namespace, label)
        if pg.enabled():
            state_saves.refuse_headless(org, home.namespace, head_key, user_id)
        out, pending = await _save_message(input, home, label, user_id, writes=found is None)
    if pending is not None:
        raise pending
    if pg.enabled() and out.indexed:
        await state_publish.replayed(org, home.namespace, [head_key])
    return out


async def _saved_turn_home(input: ConversationSaveMessageInput) -> TurnHome | None:
    """Where the save's turn is stored, under either name of its namespace (`message_home`):
    a shadow copy the saver wrote or saved before one of the namespace."""
    from server.knowledge.store import conversations as conversation_repo

    with traced("ch.query.conversation_message_exists"):
        return await conversation_repo.message_home(
            input.org,
            input.namespace,
            input.agent,
            input.conversation_id,
            input.message_id,
            writer=session_owner(),
            user_id=input.user_id,
        )


# A save of a kept turn that spelled its person's handle another way.
_SAVED_TURN_USER_TEXT = (
    "A save of a turn kept for its person names that person by their handle, as the "
    "saved-message reads and conversation.unsave_message do: send user_id {handle!r}."
)


async def _saved_turn_label(input: ConversationSaveMessageInput) -> tuple[LabelSet | None, str]:
    """The label and user of the turn the save writes (`_turn_label`), recorded only when
    the turn is written (`_write_new_turn`). The saved reads and the unsave find a saved
    turn by `user_id` as sent, so a save of a kept turn names its person's handle as the
    directory spells it: any other spelling, the handle in another case or an address tied
    to it, is refused 422 `person_entry_user`, which names the handle."""
    label, user_id = await _turn_label(
        input.org,
        input.namespace,
        "conversation.save_message",
        user_id=input.user_id,
        requested=input.per_item_outcome,
    )
    if user_id != input.user_id:
        raise ValidationError(
            _SAVED_TURN_USER_TEXT.format(handle=user_id), reason="person_entry_user"
        )
    return label, user_id


async def _claim(
    key: TurnKey, stored: StoredMessage, user_id: str
) -> tuple[bool, PublicationPending | None]:
    """Save the stored turn for `user_id`: its rows' flags ClickHouse-only, and its head
    under the Postgres authority, whose publication is sent at once. Whether the head took
    the claim, and the PublicationPending of a publication that did not land."""
    if not pg.enabled():
        await _mark_saved(key, user_id, tables=("loom.conversations",))
        return True, None
    held = await state_saves.claim(
        key.org,
        key.namespace,
        (key.thread_id, key.agent, key.msg_id),
        ts=stored.ts,
        user_id=user_id,
    )
    if held is None:
        return False, None
    try:
        await state_publish.send(held)
    except PublicationPending as e:
        return True, e
    return True, None


async def _save_message(
    input: ConversationSaveMessageInput,
    home: TurnHome,
    label: LabelSet | None,
    user_id: str,
    *,
    writes: bool,
) -> tuple[ConversationSaveMessageOutput, PublicationPending | None]:
    """The save's answer, and the PublicationPending of a claim whose publication did not
    land, which the caller raises once the embedding rows are written. The turn is the one
    `home` holds or, with `writes` (a turn found under neither name, whose `label` the caller
    computed), written there for `user_id` with `label` when none is; a turn this save
    writes answers its outcome whatever else the save answers (`_save_outcome`). A turn
    `home` held that reads as gone, removed since it was found, answers `deleted`: no turn
    is written without the label its writer's reads give it. A key another reader's copy
    holds in the shadow (`StoredEmbedding.key_held`) takes no vector row of this turn,
    which answers as one that has its own."""
    from server.knowledge.store import conversations as conversation_repo

    key = _key(input.org, home, input.agent, input.conversation_id, input.message_id)
    changed = False
    written_label: LabelSet | None = None
    embedded: EmbeddedTurn | None = None
    pending: PublicationPending | None = None
    stored = await _stored_turn(key, user_id)
    if stored is not None:
        refusal = await asyncio.to_thread(_save_refusal, stored, user_id)
        if refusal is not None:
            return _save_refused(input, refusal), pending
    elif not writes:
        return _save_refused(input, "deleted"), pending  # nothing written
    elif await asyncio.to_thread(reads_high, input.content):
        return _save_refused(input, "high_sensitivity"), pending  # nothing written

    with traced("ch.query.conversation_embedding_state"):
        emb = await conversation_repo.embedding_state(
            key.org,
            key.namespace,
            key.agent,
            key.thread_id,
            key.msg_id,
            user_id=user_id,
            embedding_model=get_embedder().model_name,
            role=stored.role if stored is not None else input.role,
            content_sha256=sha256_text(stored.content if stored is not None else input.content),
            label_sets=key.label_sets,
        )
    # Ownership first: a row another user owns refuses the same way whatever turn
    # it holds.
    if emb.foreign or emb.key_foreign:
        return _save_refused(input, "owner_mismatch"), pending
    # Another agent indexes a different turn under this key, or logged one whose
    # vector is still on its way (as an import checks under the same lease); an
    # identical turn it logged too shares the row, and the save re-embeds it under
    # this agent below.
    if emb.key_other_agent > 0 or emb.key_other_turn > 0:
        _raise_embedding_key_conflict(key.thread_id, key.msg_id)

    if stored is None:
        # A key another reader's copy holds takes no vector of this turn (below).
        stored, embedded = await _write_new_turn(input, key, label, user_id, embed=not emb.key_held)
        changed, written_label = True, label
        refusal = await asyncio.to_thread(_save_refusal, stored, user_id)
        if refusal is not None:
            return _save_outcome(_save_refused(input, refusal), written_label), pending

    if stored.unsaved:
        claimed, pending = await _claim(key, stored, user_id)
        stored = await _stored_turn(key, user_id)
        if stored is None:
            raise RuntimeError("conversation turn vanished while it was flagged saved")
        # Another user's save claimed the turn first.
        refusal = await asyncio.to_thread(_save_refusal, stored, user_id)
        if refusal is not None:
            return _save_outcome(_save_refused(input, refusal), written_label), pending
        if not claimed:
            # Tombstoned in ClickHouse alone, or taken by an erasure still running: answered
            # as ClickHouse-only answers a turn another user claimed.
            return _save_outcome(_save_refused(input, "owner_mismatch"), written_label), pending
        changed = True
    if emb.current == 0 and not emb.key_held:
        # A save interrupted between its two writes, a failed embed's placeholder, or
        # a transcript turn whose embedding never landed: embed the stored text.
        if embedded is None or embedded.excerpt != stored.content[:EMBEDDED_EXCERPT_CHARS]:
            embedded = await _embed_turn(
                stored.content,
                org=key.org,
                namespace=key.namespace,
                thread_id=key.thread_id,
                msg_id=key.msg_id,
            )
        await _store_embedding(
            conversation_repo.MessageInsert(
                org=key.org,
                namespace=key.namespace,
                agent=key.agent,
                thread_id=key.thread_id,
                msg_id=key.msg_id,
                role=stored.role,
                content=stored.content,
                user_id=user_id,
                run_id=stored.run_id,
                is_saved=True,
                saved_at=stored.saved_at,
                ts=max(stored.ts, emb.key_version_ts or stored.ts),
                writer=stored.writer,
                label_set_id=stored.label_set_id,
            ),
            embedded,
        )
        if embedded.error:
            return _save_outcome(_save_refused(input, "embed_failed"), written_label), pending
        changed = True
    elif emb.unsaved:
        await _mark_saved(key, user_id, tables=("loom.conversation_embeddings",))
        changed = True
    out = ConversationSaveMessageOutput(
        conversation_id=input.conversation_id,
        message_id=input.message_id,
        indexed=True,
        reason="" if changed else "duplicate",
        ts=stored.ts,
    )
    return _save_outcome(out, written_label), pending


async def _write_new_turn(
    input: ConversationSaveMessageInput,
    key: TurnKey,
    label: LabelSet | None,
    user_id: str,
    *,
    embed: bool,
) -> tuple[StoredMessage, EmbeddedTurn | None]:
    """Write the turn a save stores where `key` addresses it, with `label` recorded right
    before (`_record_label`, `_write_saved_turn`), embedding its text meanwhile when
    `embed`: the turn as it reads back, and the embed."""
    await _record_label(input.org, input.namespace, label)
    write = _write_saved_turn(input, key.namespace, label, user_id, once_per_identity=True)
    embedded = None
    if embed:
        _, embedded = await asyncio.gather(
            write,
            _embed_turn(
                input.content,
                org=key.org,
                namespace=key.namespace,
                thread_id=key.thread_id,
                msg_id=key.msg_id,
            ),
        )
    else:
        await write
    stored = await _stored_turn(key, user_id)
    if stored is None:
        # The deduplication window still holds a block of this turn whose rows
        # were since erased, and dropped this one.
        note_budget_shape("rewrite")
        await _write_saved_turn(input, key.namespace, label, user_id, once_per_identity=False)
        stored = await _stored_turn(key, user_id)
    if stored is None:
        raise RuntimeError("conversation turn vanished between its write and its re-read")
    return stored, embedded


def _save_outcome(
    out: ConversationSaveMessageOutput, label: LabelSet | None
) -> ConversationSaveMessageOutput:
    """`out` with the per-item outcome of the turn the save stored with `label`
    (`_outcome`), a refused save's too, since the turn stays stored; `out` for a save that
    stored no turn, or one no item attributes."""
    return out if label is None else out.model_copy(update=_outcome(label))


async def _stored_turn(key: TurnKey, user_id: str) -> StoredMessage | None:
    from server.knowledge.store import conversations as conversation_repo

    with traced("ch.query.conversation_message_state"):
        return await conversation_repo.message_state(
            key.org,
            key.namespace,
            key.agent,
            key.thread_id,
            key.msg_id,
            user_id=user_id,
            label_sets=key.label_sets,
        )


async def _write_saved_turn(
    input: ConversationSaveMessageInput,
    home: str,
    label: LabelSet | None,
    user_id: str,
    *,
    once_per_identity: bool,
) -> None:
    """The transcript row of a turn the transcript does not hold, stored in `home` for
    `user_id` with the columns of its `label` (`_turn_columns`) and flagged saved for that
    user. The namespace's Record conversations switch does not apply: saving is the
    user's own choice for that one turn."""
    from server.knowledge.store import conversations as conversation_repo

    with traced("ch.insert.conversation", role=input.role):
        await conversation_repo.append(
            conversation_repo.MessageInsert(
                org=input.org,
                namespace=home,
                agent=input.agent,
                thread_id=input.conversation_id,
                msg_id=input.message_id,
                role=input.role,
                content=input.content,
                user_id=user_id,
                # Under the Postgres authority the head holds the saved state, and the row
                # what its writer wrote.
                is_saved=not pg.enabled(),
                saved_at=None if pg.enabled() else naive_utc_now(),
                ts=naive_utc_now(),
                writer=session_owner(),
                **_turn_columns(label),
            ),
            once_per_identity=once_per_identity,
        )


def _save_refusal(stored: StoredMessage, user_id: str) -> SaveRefusal | None:
    """Why a stored turn must not be (re)claimed by `user_id`, or None. Checked
    on every save, already-saved turns included, before anything is changed."""
    if stored.tombstoned:
        return "deleted"
    # The stored role wins over the request's: only user and assistant turns are
    # embedded, so a system or tool turn cannot be found by the saved search.
    if stored.role not in ("user", "assistant"):
        return "unsupported_role"
    if any(owner not in ("-", "", user_id) for owner in stored.owners):
        return "owner_mismatch"
    # A turn that reads as high is never embedded, so the saved search could
    # never find it.
    if reads_high(stored.content):
        return "high_sensitivity"
    return None


def _save_refused(
    input: ConversationSaveMessageInput, reason: SaveRefusal
) -> ConversationSaveMessageOutput:
    return ConversationSaveMessageOutput(
        conversation_id=input.conversation_id,
        message_id=input.message_id,
        indexed=False,
        reason=reason,
        ts=naive_utc_now(),
    )


async def handle_conversation_unsave_message(
    input: ConversationUnsaveMessageInput,
) -> ConversationUnsaveMessageOutput:
    """Withdraw a message from its owner's saved-message search.

    A namespace that records transcripts keeps the turn, unflagged: the owner
    chose to record it. One that does not removes it, since the row existed
    only because of the save. A row saved by another user is reported as not
    found, never as someone else's.
    """
    from server.knowledge.store import conversations as conversation_repo

    _conversation_read_scope()
    key = (input.conversation_id, input.agent, input.message_id)
    async with conversation_repo.saved_message_write_lock(
        input.org, input.namespace, input.conversation_id
    ):
        # The turn in whichever of the thread's names holds it for the request
        # (`message_home`), its copies there alone, a shadow copy the caller wrote or saved
        # before a namespace copy; a copy another reader holds reads as no saved turn.
        with traced("ch.query.conversation_message_exists"):
            found = await conversation_repo.message_home(
                input.org,
                input.namespace,
                input.agent,
                input.conversation_id,
                input.message_id,
                writer=session_owner(),
                user_id=input.user_id,
            )
        home = found or conversation_repo.TurnHome(input.namespace)
        out = await _unsave_message(input, home)
    if pg.enabled():
        # A replay reads the head its first run released and the embedding it unsaved: it
        # answers PUBLICATION_PENDING until that run's publication lands.
        await state_publish.replayed(input.org, home.namespace, [key])
    return out


async def _unsave_message(
    input: ConversationUnsaveMessageInput, home: TurnHome
) -> ConversationUnsaveMessageOutput:
    from server.knowledge.store import conversations as conversation_repo

    key = _key(input.org, home, input.agent, input.conversation_id, input.message_id)
    turn = (key.thread_id, key.agent, key.msg_id)
    now = naive_utc_now()
    headless = pg.enabled() and pg.unstorable_key((key.org, key.namespace, *turn, input.user_id))
    saved = None
    if headless:
        # No head: the boot copy put the save in the projection alone.
        saved = await state_saves.headless_saved(key.org, key.namespace, turn)
        owner = None if saved is None else saved.user_id
    else:
        with traced("ch.query.conversation_saved_owner"):
            owner = await conversation_repo.saved_message_owner(
                key.org,
                key.namespace,
                key.agent,
                key.thread_id,
                key.msg_id,
                label_sets=key.label_sets,
                user_id=input.user_id,
            )
    if owner is None:
        owner = await conversation_repo.saved_message_owner(
            key.org,
            key.namespace,
            key.agent,
            key.thread_id,
            key.msg_id,
            table="loom.conversation_embeddings",
            label_sets=key.label_sets,
            user_id=input.user_id,
        )
    if owner != input.user_id:
        return ConversationUnsaveMessageOutput(
            conversation_id=input.conversation_id,
            message_id=input.message_id,
            found=False,
            ts=now,
        )
    with traced("ch.query.conversation_logging_enabled"):
        recording = await conversation_repo.namespace_logging_enabled(input.org, input.namespace)
    async with governance_journal.removal(
        "conversation.unsave",
        org=key.org,
        namespace=input.namespace,
        body={"conversation_id": key.thread_id, "message_id": key.msg_id, "removed": not recording},
        actor=writer_actor(),
        agent=key.agent,
        user_id=input.user_id or "-",
        session_id=key.thread_id,
    ):
        # Reconciliation needs the transcript to interpret older embedding excerpts.
        for table in reversed(conversation_repo.SAVED_MESSAGE_TABLES):
            with traced("ch.mutate.conversation_unsave", table=table):
                await conversation_repo.unsave_message(
                    table,
                    key.org,
                    key.namespace,
                    key.agent,
                    key.thread_id,
                    key.msg_id,
                    user_id=input.user_id,
                    remove=not recording,
                    when=now,
                    label_sets=key.label_sets,
                )
        if headless:
            # With no saved version the owner came from the embeddings, which the loop unsaved.
            if saved is not None:
                await state_saves.unsave_headless(saved, remove=not recording)
        elif pg.enabled():
            held = await state_saves.unsave(
                key.org, key.namespace, turn, user_id=input.user_id, remove=not recording
            )
            # The unsave's last write: a send that does not land answers PUBLICATION_PENDING.
            await state_publish.send(held)
    return ConversationUnsaveMessageOutput(
        conversation_id=input.conversation_id,
        message_id=input.message_id,
        found=True,
        removed=not recording,
        ts=now,
    )


async def handle_conversation_set_logging(
    input: ConversationSetLoggingInput,
) -> ConversationSetLoggingOutput:
    """Set the namespace's `conversation_logging_enabled`, which the Record conversations
    switch on the dashboard's Conversations page shows; conversation.append enforces it
    (no-op when off). It lives on the namespace directory row. An admin of the namespace
    sets it, and so does a writer in their own namespace (`check_may_set_logging`)."""
    await check_may_set_logging(input.org, input.namespace)
    set_at = await set_conversation_logging(input.org, input.namespace, input.enabled)
    return ConversationSetLoggingOutput(
        namespace=input.namespace, enabled=input.enabled, set_at=set_at
    )


async def handle_conversation_update(
    input: ConversationUpdateInput,
) -> ConversationUpdateOutput:
    """Update one thread's title, metadata, and/or run_id.

    Merges new fields onto the live row and re-inserts with a fresh
    `updated_at`. Returns `updated=False` when the thread doesn't exist, and the same,
    writing nothing, for a thread the caller's write reach leaves out (`_thread_hidden`).
    Refuses no-op calls (all optional fields unset) with 400 rather than
    writing a no-change row.
    """
    from fastapi import HTTPException

    from server.knowledge.store import conversations as conversation_repo

    # None and the identity sentinel "-" the SDKs stamp keep the thread's run; "" clears it.
    if input.run_id == SENTINEL:
        input = input.model_copy(update={"run_id": None})
    if input.title is None and input.metadata is None and input.run_id is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "NO_FIELDS_PROVIDED",
                "message": (
                    "conversation.update requires at least one of `title`, `metadata`, or "
                    '`run_id` (`run_id` "-" keeps the thread\'s run; "" detaches it).'
                ),
            },
        )
    _refuse_unreadable_metadata(input.metadata)

    if pg.enabled():
        return await _update_head(input)
    if await _thread_hidden(input.org, input.namespace, input.thread_id):
        return ConversationUpdateOutput(updated=False, thread_id=input.thread_id)
    existing = await conversation_repo.fetch_thread(
        input.org,
        input.namespace,
        input.agent,
        input.thread_id,
    )
    if existing is None:
        return ConversationUpdateOutput(updated=False, thread_id=input.thread_id)

    now = naive_utc_now()
    merged_title = input.title if input.title is not None else existing.get("title", "")
    merged_metadata = (
        json.dumps(input.metadata) if input.metadata is not None else existing.get("metadata", "{}")
    )
    if input.run_id is None:
        merged_run_id = existing.get("run_id", SENTINEL) or SENTINEL
    else:
        merged_run_id = input.run_id or SENTINEL

    await conversation_repo.insert_thread(
        {
            "org": input.org,
            "namespace": input.namespace,
            "agent": input.agent,
            "thread_id": input.thread_id,
            "title": merged_title,
            "metadata": merged_metadata,
            "run_id": merged_run_id,
            "user_id": existing.get("user_id", "-") or "-",
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
            "tombstoned_at": None,
            # A kept title keeps the removals of the turns it was written from.
            **(
                conversation_repo.thread_label(existing)
                if input.title is None
                else conversation_repo.ThreadLabel()
            ),
        }
    )
    return ConversationUpdateOutput(
        updated=True,
        thread_id=input.thread_id,
        updated_at=now,
    )


async def _write_reach(org: str, namespace: str) -> Reach | None:
    """The session reach a write that names a thread acts in: None for an admin of
    `namespace`, who may delete any of its sessions (`delete_verdict`), and for a caller who
    reads every session there; else the caller's reach, where a thread opens only from
    their own live turns, as `conversation.get` opens one. An admin check that could not be
    read acts as no admin and makes the answer the server's."""
    admin = await authz.row_reach(org, namespace, Role.ADMIN)
    if admin:
        return None
    reach = await session_reach(org, [namespace])
    if reach.by_ns[namespace].everyone:
        return None
    if admin is None:
        note_answered_unverified()
    return reach


async def _thread_hidden(org: str, namespace: str, thread_id: str) -> bool:
    """Whether a write that names `thread_id` answers as for a missing thread: the caller's
    write reach (`_write_reach`) holds none of its live turns. The thread row records no
    writer, so a thread the caller created and never wrote to is hidden too, as
    `conversation.get` misses it. The read follows the caller's own append, as a get's."""
    from server.core.ch import sequential_reads
    from server.knowledge.store import conversations as conversation_repo

    reach = await _write_reach(org, namespace)
    if reach is None:
        return False
    with sequential_reads():
        live = await conversation_repo.live_threads(org, namespace, [thread_id], reach=reach)
    return not live


async def _held_by_others(org: str, namespace: str, thread_id: str) -> bool:
    """Whether `conversation.create` leaves the thread alone: hidden from the caller
    (`_thread_hidden`) and holding a head or a row of any writer, live or deleted
    (`session_writers`, the rows `conversation.delete` judges). A thread id nothing holds
    is fresh, and its create writes the head."""
    if not await _thread_hidden(org, namespace, thread_id):
        return False
    session = (namespace, thread_id)
    head, found = await asyncio.gather(
        thread_heads.fetch_thread(org, namespace, None, thread_id),
        session_lexical.session_writers(org, [session]),
    )
    return head is not None or session in found.writers or session in found.apart


async def _update_head(input: ConversationUpdateInput) -> ConversationUpdateOutput:
    """conversation.update under the Postgres authority: one statement sets the fields sent
    on the thread's head, read nowhere first, so a concurrent update of another field keeps
    both and an update after the thread's erasure finds no head. A field it refuses is
    refused before the caller's write reach is judged, as for a missing thread, and a key
    Postgres cannot store holds no head."""
    org, namespace, thread_id = input.org, input.namespace, input.thread_id
    key = (org, namespace, thread_id, input.agent)
    title = input.title
    metadata = None if input.metadata is None else json.dumps(input.metadata)
    run_id = None if input.run_id is None else input.run_id or SENTINEL
    found = pg_threads.check_update(*key, title=title, metadata=metadata, run_id=run_id)
    if not found or await _thread_hidden(org, namespace, thread_id):
        return ConversationUpdateOutput(updated=False, thread_id=thread_id)
    head = await pg_threads.update(*key, title=title, metadata=metadata, run_id=run_id)
    if head is None:
        return ConversationUpdateOutput(updated=False, thread_id=thread_id)
    return ConversationUpdateOutput(
        updated=True, thread_id=thread_id, updated_at=to_naive_utc(head.updated_at)
    )


# Not a setting: one person's unfinished session deletes; the intake fence reads 100 open
# sagas a page (`refusals.py`), so a person cannot fill it.
SESSION_SAGAS_PER_REQUESTER = 3

# The steps that delete a session's rows, which the answer counts: the saga's census step
# deletes nothing, and `instance_transfers.drop` drops the org's transfer bundles whole,
# which only a platform admin reads.
_SESSION_STEPS = frozenset(name for name, _ in SESSION_STEPS) - {"instance_transfers.drop"}


async def handle_conversation_delete(
    input: ConversationDeleteInput,
) -> ConversationDeleteOutput:
    """Delete one session for good through a session erasure saga (`erase_session`): its
    recorded turns, thread row and embeddings and the turns kept for extraction, every
    agent's. An admin of the namespace may delete any session; anyone else only one every
    row of which they wrote (`delete_verdict`), of the turns of its namespace's derived
    shadow those the caller reads alone, and of the evidence turns there those the caller
    wrote alone (`session_writers`): another reader's turn there neither refuses nor shows,
    and is erased with the session. A caller who wrote none of it is answered as for a
    missing session, never with a 403 that would confirm it exists, unless an unfinished
    delete of it is their own: they are answered that one, whose turns may be gone already.

    Under the session's cluster lease, a saga of the session still running is answered as it
    stands, and a requester with `SESSION_SAGAS_PER_REQUESTER` unfinished session deletes is
    refused with a retryable 503 until one ends. Until every replica knows the session scope,
    `erase_session` answers a retryable 503 (rolling upgrades).

    The erasure deletes the turns of every label set in the derived shadow, and the evidence
    turns and chunks a capture stored there, whatever the caller is served, so the answer
    counts what each step deleted only in an org that holds no labelled row
    (`label_scope.may_hold_labelled_rows`, decided before the erasure): elsewhere a count
    would tell the caller how many rows the session held that they cannot read. It never
    counts the org's transfer bundles the erasure drops (`_SESSION_STEPS`)."""
    from fastapi import HTTPException

    from server.knowledge.store import conversations as conversation_repo

    org, namespace, session_id = input.org, input.namespace, input.session_id
    if input.confirm_thread_id != session_id:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CONFIRM_THREAD_ID_MISMATCH",
                "message": (
                    "`confirm_thread_id` must equal the session id (`thread_id`, or the id "
                    "inside `ref`). Mid-weight defense against destructive UI-dropdown "
                    "accidents."
                ),
            },
        )
    me = session_owner()
    requester = me or "conversation.delete"
    own = await _authorize_session_delete(org, namespace, session_id, me, requester)
    if own is not None:
        return _unfinished_delete(session_id, own)
    counted = not await label_scope.may_hold_labelled_rows(org)
    async with conversation_repo.saved_message_write_lock(org, namespace, session_id):
        # One read inside the lease, so two deletes of a session on two replicas open one saga.
        open_sagas = await ledger_reads.open_session_sagas(
            org, namespace, session_id, requester=requester
        )
        for saga in open_sagas:
            if (saga["namespace"], saga["session_id"]) == (namespace, session_id):
                return _unfinished_delete(session_id, saga)
        held = sum(saga["requester"] == requester for saga in open_sagas)
        if held >= SESSION_SAGAS_PER_REQUESTER:
            raise OverloadedError(
                "your earlier session deletes have not finished; retry in a minute",
                retry_after_s=60,
            )
        with governance_journal.not_journalled("conversation.delete"):
            out = await erasure_handlers.erase_session(
                org, namespace, session_id, requester=requester
            )
    rows = {step.step: step.rows_affected for step in out.steps if step.step in _SESSION_STEPS}
    if not counted:
        rows = {}
    return ConversationDeleteOutput(
        thread_id=session_id,
        erasure_id=out.erasure_id,
        status=out.status,
        # A failed saga carries a completed_at too: it ended, but deleted nothing for good.
        deleted_at=out.completed_at if out.status == "completed" else None,
        rows_affected=rows,
        total=sum(rows.values()),
    )


def _unfinished_delete(session_id: str, saga: dict[str, Any]) -> ConversationDeleteOutput:
    """The answer for a session whose erasure `saga` (`open_session_sagas`) will still run."""
    return ConversationDeleteOutput(
        thread_id=session_id,
        erasure_id=str(saga["erasure_id"]),
        status="failed" if saga["state"] == "failed" else "in_progress",
    )


async def _authorize_session_delete(
    org: str, namespace: str, session_id: str, me: str, requester: str
) -> dict[str, Any] | None:
    """Refuse the delete unless `delete_verdict` allows it: a 404 for a caller who wrote
    none of the session (or a session with no rows), a 403 that names no other writer for
    one who wrote part of it, which they already read. In place of the 404, `requester`'s
    own unfinished erasure of the session, whose rows it may have deleted: one another
    person asked for is not told."""
    found, admin = await asyncio.gather(
        session_lexical.session_writers(org, [(namespace, session_id)]),
        authz.row_reach(org, namespace, Role.ADMIN),
    )
    mine = () if admin else await my_writer_list(org, me)
    session = (namespace, session_id)
    verdict = delete_verdict(
        found.writers.get(session, set()),
        mine,
        admin=bool(admin),
        apart=found.apart.get(session, set()),
    )
    if verdict == "allowed":
        return None
    if verdict == "none":
        for saga in await ledger_reads.open_session_sagas(
            org, namespace, session_id, requester=requester
        ):
            if (saga["requester"], saga["namespace"], saga["session_id"]) == (requester, *session):
                return saga
    if admin is None:  # the admin check could not be read: the refusal is the server's
        note_answered_unverified()
    if verdict == "part":
        raise AuthInsufficientError(
            f"part of session {quoted_name(session_id)} was written by another writer or "
            f"before Loom recorded writers; an admin of {quoted_name(namespace)} can delete it"
        )
    raise NotFoundError(f"no session {session_id} of yours in {namespace}")


async def deletable_sessions(
    org: str, sessions: set[tuple[str, str]], mine: tuple[str, ...]
) -> set[tuple[str, str]]:
    """Those of `sessions` (namespace, session id) the caller may delete, by the rule
    `conversation.delete` applies (`delete_verdict`), with `mine` the caller's writer list:
    one statement for the writers of all of them and one admin check per namespace."""
    if not sessions:
        return set()
    namespaces = sorted({namespace for namespace, _ in sessions})
    with keeping_unverified():
        found, admin_flags = await asyncio.gather(
            session_lexical.session_writers(org, sorted(sessions)),
            asyncio.gather(*(authz.row_reach(org, ns, Role.ADMIN) for ns in namespaces)),
        )
    admin_of = {ns for ns, admin in zip(namespaces, admin_flags, strict=True) if admin}
    return {
        session
        for session in sessions
        if delete_verdict(
            found.writers.get(session, set()),
            mine,
            admin=session[0] in admin_of,
            apart=found.apart.get(session, set()),
        )
        == "allowed"
    }


async def handle_conversation_get(
    input: ConversationGetInput,
) -> ConversationGetOutput:
    """Fetch one thread's metadata + optional message slice, or the turns around a ref.

    The `msg_count` read is unconditional (cheap) so callers can decide
    whether to flip `include_messages` based on size.

    The reads run under `sequential_reads()`: a `get` that follows the caller's own
    `append` must see the turn, and the count and the slice must agree. Without it, on a
    multi-replica service the two statements can land on different replicas and report
    `msg_count=1` with zero messages until replication catches up (~4 s observed). One
    thread's rows are a point read, so the Keeper round-trip is cheap here.
    """
    from server.core.ch import sequential_reads

    if input.ref is not None:
        # The model checked the ref, so it parses.
        [result] = await read_turns_around(
            input.org,
            input.namespace,
            [parse_ref(input.ref)],
            window=input.window,
            # A sketch compares whole turns, then cuts the ones it samples.
            max_chars=None if input.mode == "sketch" else input.max_chars,
        )
        if input.mode == "sketch":
            # Evidence refs follow write order, which can differ from observation order.
            result.turns.sort(key=lambda turn: turn.ts)
    elif input.thread_id is not None:
        with sequential_reads():
            result = await _conversation_get_reads(input, input.thread_id)
    else:
        raise ValidationError("pass ref or thread_id")

    if input.mode == "sketch":
        result.turns = await asyncio.to_thread(_sketch_turns, result.turns, input.max_chars)
    return result


def _sketch_turns(turns: list[_SessionTurn], max_chars: int) -> list[_SessionTurn]:
    selected = sketch([(turn.said, turn.content) for turn in turns], max_chars)
    out = []
    for i, cut in selected:
        turn = turns[i]
        # A sample must be replayable under the existing reference contract. Do not
        # shorten escaped ids or relax the input bound to manufacture a reference.
        try:
            if len(turn.ref) > CONVERSATION_REF_MAX_LENGTH:
                raise ValueError("reference too long")
            parse_ref(turn.ref)
        except ValueError:
            raise ValidationError(
                "sketch cannot return a replayable ref; use the default read"
            ) from None
        if len(turn.content) > cut:
            turn = turn.model_copy(update={"content": turn.content[:cut], "truncated": True})
        out.append(turn)
    return out


async def _numbered_page(
    org: str, namespace: str, thread_id: str, page: list[MessageRow], reach: Reach
) -> list[_SessionTurn]:
    """Only turns from the requested page, whole, with their session-wide search numbers."""
    rows = await asyncio.to_thread(
        without_high, [r for r in page if r.role in ("user", "assistant")], lambda r: r.content
    )
    if not rows:
        return []
    numbered = await session_lexical.conversation_turn_numbers(
        org, [(namespace, thread_id, r.msg_id) for r in rows]
    )
    # A message id can name different text from different agents. Match the text too,
    # and serve only the page's own rows and writer labels.
    numbers = {(r["msg_id"], r["turn_text"]): int(r["n"]) for r in numbered}
    labels = await _writer_labels(
        org, {r.writer for r in rows}, reach.mine, own=reach.by_ns[namespace].own
    )
    turns: dict[int, _SessionTurn] = {}
    for row in rows:
        n = numbers.get((row.msg_id, row.content))
        if n is None or row.role not in ("user", "assistant"):
            continue
        turn = _SessionTurn(
            ref=format_ref(thread_id, n),
            said=row.role,
            ts=row.ts,
            by=labels[row.writer],
            content=row.content,
        )
        # Keep a stable representative among duplicate rows within this page.
        previous = turns.get(n)
        if previous is None or (turn.ts, turn.by) < (previous.ts, previous.by):
            turns[n] = turn
    # Session-wide numbers can reflect another agent's timestamp. The sketch
    # describes this page, so order by the timestamps it actually returns.
    return [turn for _, turn in sorted(turns.items(), key=lambda item: (item[1].ts, item[0]))]


# The sessions a batch of refs reads at once (`read_turns_around`).
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_SESSION_READS_AT_ONCE = 4


async def read_turns_around(
    org: str,
    namespace: str,
    refs: Sequence[SessionRef],
    *,
    window: int,
    max_chars: int | None,
    needles: Sequence[str] = (),
) -> list[ConversationGetOutput]:
    """For each of `refs`, in order, the live turns `window` either side of its turn,
    numbered as search numbers them, each cut to `max_chars` (None: whole): its head, or
    with `needles` the characters centred on the first of them it holds, as a search hit's
    excerpt (`session_refs.excerpt`). A session is read in the first namespace that holds it, the
    addressed one and then the caller's others in fan-out order (where a search hit can
    come from), under the caller's reach in that namespace. A missing session, a turn
    outside the reach and a held-back turn answer alike, so a turn the caller may not read
    looks missing. The fan-out, the reach, the writers' labels and who may delete are read
    once for all the refs; each session's holder, thread and turns once, its turns those
    some ref's window holds, `_SESSION_READS_AT_ONCE` sessions at a time. A found answer
    keeps, off the wire, whether its namespace records conversations (`_recorded`)."""
    from server.core.ch import sequential_reads

    out = [ConversationGetOutput(found=False, thread_id=ref.session_id) for ref in refs]
    namespaces = (await namespaces_to_search(org, namespace, "all_mine")).read
    turns: dict[str, list[int]] = {}
    for ref in refs:
        turns.setdefault(ref.session_id, []).append(ref.turn)
    # As on a thread read: a read right after the caller's own append sees the turn.
    with sequential_reads():
        sources = await bounded_gather(
            _SESSION_READS_AT_ONCE,
            (session_lexical.session_source(org, namespaces, sid) for sid in turns),
        )
        held = {
            sid: holder
            for sid, found in zip(turns, sources, strict=True)
            if (holder := first_holder(found, namespaces)) is not None
        }
        if not held:
            return out
        reach = await session_reach(org, sorted({ns for ns, _ in held.values()}))
        recorded = [sid for sid, (_, source) in held.items() if source == "conversation"]
        windows, heads = await asyncio.gather(
            bounded_gather(
                _SESSION_READS_AT_ONCE,
                (_turn_window(org, sid, held[sid], turns[sid], window, reach) for sid in held),
            ),
            bounded_gather(
                _SESSION_READS_AT_ONCE,
                (thread_heads.fetch_thread(org, held[sid][0], None, sid) for sid in recorded),
            ),
        )
    # Turns can be long: the sensitivity check runs off the event loop.
    kept = await asyncio.to_thread(lambda: [without_high(rows, _turn_text) for rows in windows])
    session_rows = dict(zip(held, kept, strict=True))
    around: dict[int, list[dict[str, Any]]] = {}
    for i, ref in enumerate(refs):
        rows = [
            r for r in session_rows.get(ref.session_id, ()) if abs(int(r["n"]) - ref.turn) <= window
        ]
        if any(int(r["n"]) == ref.turn for r in rows):
            around[i] = rows
    if not around:
        return out
    mine = reach.mine
    writers = {_turn_writer(r["writers"], mine) for rows in around.values() for r in rows}
    creators, may_delete = await asyncio.gather(
        token_creators(org, writers.difference(mine)),
        deletable_sessions(
            org, {(held[refs[i].session_id][0], refs[i].session_id) for i in around}, mine
        ),
    )
    threads = dict(zip(recorded, heads, strict=True))
    for i, rows in around.items():
        sid = refs[i].session_id
        ns, source = held[sid]
        own = reach.by_ns[ns].own
        thread = threads.get(sid) or {}
        out[i] = ConversationGetOutput(
            found=True,
            thread_id=sid,
            namespace=ns,
            source=source,
            title=thread.get("title", "") or "",
            created_at=thread.get("created_at"),
            updated_at=thread.get("updated_at"),
            msg_count=int(rows[0]["total"]),
            turns=[
                _session_turn(
                    sid,
                    r,
                    by=by_label(_turn_writer(r["writers"], mine), mine, own=own, creators=creators),
                    cut=max_chars,
                    needles=needles,
                )
                for r in rows
            ],
            deletable=(ns, sid) in may_delete,
        )
        out[i]._recorded = reach.by_ns[ns].recording
    return out


async def _turn_window(
    org: str,
    session_id: str,
    held: tuple[str, str],
    turns: Sequence[int],
    window: int,
    reach: Reach,
) -> list[dict[str, Any]]:
    """The rows of the session `session_id` within `window` of one of `turns`, in the
    namespace and source that hold it (`held`), those the caller's reach there admits. The
    turns between two refs' windows are not read: refs far apart in a long session read
    their windows alone."""
    namespace, source = held
    writers = None if reach.by_ns[namespace].everyone else reach.mine
    numbers = {n for turn in turns for n in range(max(1, turn - window), turn + window + 1)}
    read = (
        session_lexical.conversation_window
        if source == "conversation"
        else session_lexical.evidence_window
    )
    return await read(org, namespace, session_id, numbers, writers=writers)


def _turn_text(row: Mapping[str, Any]) -> str:
    return str(row["turn_text"])


def _session_turn(
    session_id: str, row: Mapping[str, Any], *, by: str, cut: int | None, needles: Sequence[str]
) -> _SessionTurn:
    """A window row as the answer lists it: its ref, who wrote it as a search hit labels
    it (`by`), and its text cut to `cut` characters (None: whole), centred on the first of
    `needles` it holds when there are any."""
    text = str(row["turn_text"])
    cut = len(text) if cut is None else cut
    return _SessionTurn(
        ref=format_ref(session_id, int(row["n"])),
        said=row["said"],
        ts=row["ts"],
        by=by,
        content=excerpt(text, needles, cut) if needles else text[:cut],
        truncated=len(text) > cut,
    )


async def _writer_labels(
    org: str, writers: set[str], mine: tuple[str, ...], *, own: bool
) -> dict[str, str]:
    """writer -> who wrote a turn, as a search hit labels it (`by_label`). Labelled once per
    distinct writer, so a long page reads the token registry once per other writer's token,
    not once per turn."""
    creators = await token_creators(org, writers.difference(mine))
    return {w: by_label(w, mine, own=own, creators=creators) for w in writers}


async def _thread_entries(
    org: str, namespace: str, rows: list[MessageRow], reach: Reach
) -> list[_ConversationEntry]:
    """A thread read's rows as `conversation.get` and `conversation.list` answer them, each
    with who wrote it, labelled as a search hit and a ref read label it."""
    own = reach.by_ns[namespace].own
    labels = await _writer_labels(org, {r.writer for r in rows}, reach.mine, own=own)
    return [
        _ConversationEntry(
            msg_id=r.msg_id,
            agent=r.agent,
            by=labels[r.writer],
            role=r.role,
            content=r.content,
            reasoning=r.reasoning,
            user_id=r.user_id,
            run_id=r.run_id,
            metadata=metadata_object(r.metadata),
            tokens=r.tokens,
            ts=r.ts,
        )
        for r in rows
    ]


def _turn_writer(writers: list[str], mine: tuple[str, ...]) -> str:
    """The writer a turn is labelled with when several logged it: the caller when they are
    one of them, else the first by name."""
    return next((w for w in writers if w in mine), min(writers, default=""))


def _thread_reader(agent: str) -> str | None:
    """The agent filter for one thread's reads: "*" or "-" reads every agent's turns
    (a caller that has only the thread id: a search hit, a memory's source), as
    conversation.search reads them."""
    return None if agent in ("*", SENTINEL) else agent


async def _conversation_get_reads(
    input: ConversationGetInput, thread_id: str
) -> ConversationGetOutput:
    from server.knowledge.store import conversations as conversation_repo

    agent = _thread_reader(input.agent)
    reach = await session_reach(input.org, [input.namespace])
    thread = await thread_heads.fetch_thread(
        input.org,
        input.namespace,
        agent,
        thread_id,
    )

    msg_count = await conversation_repo.count_thread_msgs(
        input.org,
        input.namespace,
        agent,
        thread_id,
        reach=reach,
    )

    # A thread exists if it carries a metadata row (conversation.create) OR
    # any messages. The thread LIST is derived from messages alone
    # (handle_conversation_threads), so an append-only thread — built without
    # a prior conversation.create — is real and must be openable. The
    # metadata row is enrichment (title/run_id); absent, those default empty.
    # It records no writer, and the titler writes its title from the opening
    # turns, so where the caller reads only their own sessions a thread with
    # none of their turns is missing: its title may summarise another member's.
    if msg_count == 0 and (thread is None or not reach.by_ns[input.namespace].everyone):
        return ConversationGetOutput(found=False, thread_id=thread_id)
    thread_row: Mapping[str, Any] = thread if thread is not None else {}

    messages: list[_ConversationEntry] = []
    next_cursor: str | None = None
    writer = agent or ""
    turns: list[_SessionTurn] = []
    if input.include_messages or input.mode == "sketch":
        # list_thread has no offset arg, so pull (offset + limit) and slice.
        # `order="desc"` counts the page from the newest turn, so offset 0
        # is the thread's tail and the messages come back newest first.
        # Oldest first, one row past the page says whether another follows.
        peek = 1 if input.order == "asc" else 0
        rows = await conversation_repo.list_thread(
            input.org,
            input.namespace,
            agent,
            thread_id,
            limit=input.offset + input.limit + peek,
            order=input.order,
            reach=reach,
        )
        page = rows[input.offset : input.offset + input.limit]
        if input.order == "asc" and page and len(rows) > input.offset + input.limit:
            next_cursor = _encode_cursor(page[-1].ts, page[-1].msg_id)
        if page and not writer:
            writer = max(page, key=lambda r: r.ts).agent
        if input.mode == "sketch":
            turns = await _numbered_page(input.org, input.namespace, thread_id, page, reach)
        else:
            messages = await _thread_entries(input.org, input.namespace, page, reach)

    return ConversationGetOutput(
        found=True,
        thread_id=thread_id,
        title=thread_row.get("title", "") or "",
        metadata=metadata_object(thread_row.get("metadata")),
        run_id=thread_row.get("run_id", "-") or "-",
        user_id=thread_row.get("user_id", "-") or "-",
        # The owner (the thread row's agent), else the latest writer read.
        agent=thread_row.get("agent", "") or writer,
        created_at=thread_row.get("created_at"),
        updated_at=thread_row.get("updated_at"),
        msg_count=msg_count,
        messages=messages,
        turns=turns,
        next_cursor=next_cursor,
        deletable=bool(
            await deletable_sessions(input.org, {(input.namespace, thread_id)}, reach.mine)
        ),
    )


async def handle_conversation_list(
    input: ConversationListInput,
) -> ConversationListOutput:
    """Paginate one thread's history in chronological order."""
    from server.knowledge.store import conversations as conversation_repo

    after = _decode_cursor(input.cursor) if input.cursor else None
    reach = await session_reach(input.org, [input.namespace])
    async with state_publish.conversation_reads(input.org, [input.namespace]):
        rows = await conversation_repo.list_thread(
            input.org,
            input.namespace,
            _thread_reader(input.agent),
            input.thread_id,
            run_id=named(input.run_id),
            after=after,
            limit=input.limit + 1,  # +1 to detect "more"
            reach=reach,
        )

    truncated = len(rows) > input.limit
    page = rows[: input.limit]
    entries = await _thread_entries(input.org, input.namespace, page, reach)
    next_cursor = _encode_cursor(page[-1].ts, page[-1].msg_id) if page and truncated else None
    return ConversationListOutput(rows=entries, next_cursor=next_cursor)


def _conversation_read_scope() -> ReadFilters:
    """The request's read scope for conversation rows. They carry a user but no
    session, so a session-bounded token cannot be kept to its rows and is refused."""
    scope = request_scope()
    if scope.scope == "own_session":
        raise AuthInsufficientError(
            "conversation rows carry no session_id, so read_scope=own_session cannot "
            "bound them; call with an own_user or namespace-scoped token"
        )
    return scope


async def readable_threads(
    org: str, namespace: str, thread_ids: list[str], scope: ReadFilters
) -> set[str]:
    """Those of `thread_ids` whose conversation a caller of `scope` can open in the
    namespace: a thread with a live message in the caller's session reach, as
    `conversation.get` opens one. None under a scope bounded below the namespace. It
    answers a reader outside the conversation ops that names threads: a thread it leaves
    out reads as one that does not exist. A namespace directory that cannot be read raises
    `PostgresUnavailableError` when the registry's Postgres head is unreachable and
    `BackendUnavailableError` otherwise, as every reach read does."""
    from server.knowledge.store import conversations as conversation_repo

    if scope.narrowed:
        return set()
    reach = await session_reach(org, [namespace])
    found: set[str] = set()
    async with state_publish.conversation_reads(org, [namespace]):
        for part in ch_params.chunks(thread_ids):
            found |= await conversation_repo.live_threads(org, namespace, part, reach=reach)
    return found


async def readable_turns(
    org: str, namespace: str, turns: dict[str, set[str]], scope: ReadFilters, reach: Reach
) -> dict[str, set[str]]:
    """Of `turns` ({thread_id: msg_ids}), each thread a caller of `scope` can open in the
    namespace, as `conversation.get` opens one: a thread with a live message in the
    caller's session `reach` (`session_reach`, which the caller reads beside its own
    reads). Each maps to those of its msg_ids that are live and in reach. {} under a scope
    bounded below the namespace, and for no turns."""
    from server.knowledge.store import conversations as conversation_repo

    if scope.narrowed or not turns:
        return {}
    # Cut by (thread, turn), "" for a thread asked with no turn: one thread can carry
    # every turn, so a cut by thread alone may not fit.
    pairs = [(t, m) for t, ids in turns.items() for m in ids or ("",)]
    live: dict[str, set[str]] = {}
    async with state_publish.conversation_reads(org, [namespace]):
        for part in ch_params.chunks_multi(
            pairs, widths=lambda pair: [ch_params.rendered_width(v) for v in pair]
        ):
            found = await conversation_repo.live_turns(
                org,
                namespace,
                list(dict.fromkeys(t for t, _ in part)),
                list(dict.fromkeys(m for _, m in part if m)),
                reach=reach,
            )
            for thread, msgs in found.items():
                live.setdefault(thread, set()).update(msgs & turns[thread])
    return live


async def handle_conversation_search(
    input: ConversationSearchInput,
    *,
    deletable: bool = True,
    view: CoverageView = "summary",
) -> ConversationSearchOutput:
    """Past-session turns by words, phrase or meaning (`session_search`). The identity
    sentinel "-" the SDKs stamp on run_id and user_id filters nothing here. Each hit says
    whether the caller may delete its session (`deletable_sessions`), unless a caller that
    never shows it passes `deletable=False` and saves the reads. The coverage block is
    finished in `view`: a caller that joins its leg into a block of its own asks for
    `full`, which leaves every unread namespace named. A `page` serves the turns a reply
    budget cut from an earlier answer (`_parked_page`)."""
    scope = _conversation_read_scope()
    if input.page.strip():
        return await _parked_page(input, view)
    namespaces, skipped = await namespaces_to_search(
        input.org, input.namespace, input.namespace_scope
    )
    has_query = bool(input.query.strip())
    page = await session_search.search(
        SessionQuery(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            namespaces=namespaces,
            query=input.query,
            phrase=input.phrase,
            mode=input.search_mode,
            order=input.order or ("relevance" if has_query else "recent"),
            since=input.since,
            until=input.until,
            mine=input.mine,
            thread_id=input.thread_id or None,
            role=input.role or None,
            run_id=named(input.run_id),
            user_id=named(input.user_id),
            top_k=input.top_k,
            lexical_weight=input.lexical_weight,
            scope=scope,
            repo=input.repo,
        )
    )
    sessions = {(h.namespace, h.session_id) for h in page.hits}
    may_delete = await deletable_sessions(input.org, sessions, page.mine) if deletable else set()
    return ConversationSearchOutput(
        hits=[
            _wire_hit(
                h,
                home=input.namespace,
                deletable=(h.namespace, h.session_id) in may_delete,
                recorded=h.namespace in page.recording,
            )
            for h in page.hits
        ],
        coverage=fanout_coverage("conversations", unread=skipped, hits=len(page.hits), view=view),
        lexical_truncated=page.lexical_truncated,
        empty_note=page.empty_note,
    )


# Why a page of parked turns serves none.
_PAGE_UNREAD_NOTE = (
    "No turn of this page can be read now: each was removed or left your reach since the search"
)


async def _parked_page(
    input: ConversationSearchInput, view: CoverageView
) -> ConversationSearchOutput:
    """The page `input.page` names of the turns a reply budget cut from an earlier search:
    each read again by its ref under the caller's current access, in parked order, those
    that fail counted `changed_since_page`. No search runs. A handle that is unknown,
    expired, of another op or parked for another principal answers no hits."""
    # Imported here: `parked` reads turns through this module.
    from server.memory.app import search_pages
    from server.memory.app.loom_search import parked

    found = await parked.read_page("conversation.search", input.org, input.namespace, input.page)
    answer = await parked.serve_page(op="conversation.search", found=found)
    if answer is None:
        return ConversationSearchOutput(
            hits=[],
            coverage=parked.expired_coverage("conversations", view=view),
            empty_note=search_pages.PAGE_EXPIRED_REASON,
        )
    hits = answer.hits("conversations")
    output = ConversationSearchOutput(
        hits=hits,
        coverage=parked.page_coverage(answer, view=view),
        empty_note="" if hits else _PAGE_UNREAD_NOTE,
    )
    output._parked_page = answer.parked_page()
    return output


def _wire_hit(hit: SessionHit, *, home: str, deletable: bool, recorded: bool) -> _ConversationHit:
    wire = _ConversationHit(
        ref=hit.ref,
        thread_id=hit.session_id,
        msg_id=hit.msg_id,
        said=hit.said,
        ts=hit.ts,
        title=hit.title,
        by=hit.by,
        content_excerpt=hit.excerpt,
        namespace="" if hit.namespace == home else hit.namespace,
        source=hit.source,
        match=hit.match,
        deletable=deletable,
    )
    wire._recorded = recorded
    return wire


async def handle_conversation_search_saved_messages(
    input: ConversationSearchSavedMessagesInput,
) -> ConversationSearchSavedMessagesOutput:
    """Search only the messages this user saved through save_message, in one namespace:
    session search over the saved turns, its `user_id` kept exact (it is the owner)."""
    page = await session_search.search(
        SessionQuery(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            namespaces=[input.namespace],
            query=input.query,
            phrase=None,
            mode=input.search_mode,
            order="relevance",
            since=None,
            until=None,
            mine=False,
            thread_id=input.conversation_id,
            role=input.role,
            run_id=None,
            user_id=input.user_id,
            top_k=input.top_k,
            lexical_weight=input.lexical_weight,
            scope=_conversation_read_scope(),
            sources=("conversation",),
            saved_only=True,
        )
    )
    return ConversationSearchSavedMessagesOutput(
        hits=[
            _SavedMessageHit(
                conversation_id=h.session_id,
                message_id=h.msg_id,
                role=h.said,
                content_excerpt=h.excerpt,
                ts=h.ts,
            )
            for h in page.hits
        ]
    )


async def handle_conversation_list_saved_messages(
    input: ConversationListSavedMessagesInput,
) -> ConversationListSavedMessagesOutput:
    """List one user's saved messages, newest first, a page at a time: those inside the
    caller's session reach, as `conversation.search_saved_messages` finds them. A
    namespace directory that cannot be read refuses the call (`session_reach`), as it
    refuses `conversation.list`."""
    from server.knowledge.store import conversations as conversation_repo
    from server.settings import settings

    # Read once, so the length read from ClickHouse and the cut agree.
    size = settings.conversation_search_excerpt_chars
    scope = _conversation_read_scope()
    before: tuple[datetime, str, str] | None = None
    if input.cursor:
        ts, ids = _decode_cursor(input.cursor)
        thread_id, _, msg_id = ids.partition("\x1f")
        before = (ts, thread_id, msg_id)
    reach = await session_reach(input.org, [input.namespace])
    with traced("ch.query.conversation_list_saved"):
        async with state_publish.conversation_reads(input.org, [input.namespace]):
            rows = await conversation_repo.list_saved_messages(
                input.org,
                input.namespace,
                input.agent,
                scope=scope,
                user_id=input.user_id,
                # The excerpt the listing shows and a margin past it: a key crossing the
                # cut reads as high in what is checked.
                listed=size + LISTED_MARGIN_CHARS,
                conversation_id=input.conversation_id,
                before=before,
                limit=input.limit + 1,  # +1 to detect "more"
                reach=reach,
            )
    page = rows[: input.limit]
    # Listed without the text when it reads as high, as memory.list lists a
    # 'high' row. Checking every text is CPU work; it runs off the event loop.
    listed = await asyncio.to_thread(lambda: [listed_text(r["content"]) for r in page])
    hits = [
        _SavedMessageHit(
            conversation_id=r["thread_id"],
            message_id=r["msg_id"],
            role=r["role"],
            content_excerpt=_excerpt(text, size),
            ts=r["saved_at"],
        )
        for r, text in zip(page, listed, strict=True)
        if r["role"] in ("user", "assistant")
    ]
    next_cursor = None
    if len(rows) > input.limit and page:
        last = page[-1]
        next_cursor = _encode_cursor(last["saved_at"], f"{last['thread_id']}\x1f{last['msg_id']}")
    project_rows(
        hits, _SavedMessageHit, input.fields, always=frozenset({"conversation_id", "message_id"})
    )
    return ConversationListSavedMessagesOutput(rows=hits, next_cursor=next_cursor)


async def handle_conversation_saved_status(
    input: ConversationSavedStatusInput,
) -> ConversationSavedStatusOutput:
    """Report which of one conversation's messages this user has saved, among the turns
    inside the caller's session reach: a saved turn outside it is not reported, as
    `conversation.list_saved_messages` does not list it. A namespace directory that cannot
    be read refuses the call (`session_reach`)."""
    from server.knowledge.store import conversations as conversation_repo

    scope = _conversation_read_scope()
    reach = await session_reach(input.org, [input.namespace])
    with traced("ch.query.conversation_saved_status", asked=len(input.message_ids)):
        async with state_publish.conversation_reads(input.org, [input.namespace]):
            saved = await conversation_repo.saved_message_ids(
                input.org,
                input.namespace,
                input.agent,
                input.conversation_id,
                input.message_ids,
                scope=scope,
                user_id=input.user_id,
                reach=reach,
            )
    return ConversationSavedStatusOutput(
        saved=[m for m in dict.fromkeys(input.message_ids) if m in saved]
    )


def _excerpt(content: str, size: int) -> str:
    return content[:size] + "…" if len(content) > size else content


async def handle_conversation_threads(input: ConversationThreadsInput) -> ConversationThreadsOutput:
    """Recent thread list grouped over loom.conversations.

    Group by thread_id, aggregate message count + first/last seen,
    project the most recent message's role + content excerpt so the
    Conversations page has something to click without typing a query.
    """
    from server.knowledge.store import conversations as conversation_repo

    reach = await session_reach(input.org, [input.namespace])
    async with state_publish.conversation_reads(input.org, [input.namespace]):
        rows = await conversation_repo.recent_threads(
            input.org,
            input.namespace,
            window_days=int(input.window_days),
            limit=input.limit,
            offset=input.offset,
            agent=_thread_reader(input.agent) if input.agent else None,
            count_turns=not input.fields or "msg_count" in input.fields,
            last_turn=not input.fields
            or bool({"agent", "last_role", "last_content_excerpt"} & set(input.fields)),
            reach=reach,
        )
    # Titles live on the conversation_threads metadata table (set by
    # conversation.create), read for the listed threads only.
    titles = await thread_heads.namespace_titles(
        input.org, input.namespace, [str(r["thread_id"]) for r in rows]
    )
    # Listed across the namespace: a last turn or a title that reads as high is
    # listed without its text, as memory.list lists a 'high' row. The excerpt and
    # LISTED_MARGIN_CHARS characters past it are checked, so a key that crosses the
    # excerpt's cut is caught too. Checking every text is CPU work; it runs off the
    # event loop.
    listed = await asyncio.to_thread(
        lambda: [
            (listed_text(str(r["last_content"])), listed_text(titles.get(str(r["thread_id"]), "")))
            for r in rows
        ]
    )
    threads = [
        ConversationThreadSummary(
            thread_id=str(r["thread_id"]),
            agent=str(r["last_agent"]),
            msg_count=int(r["msg_count"]),
            first_seen=r["first_seen"],
            last_seen=r["last_seen"],
            last_role=str(r["last_role"]),
            last_content_excerpt=last_content[:THREAD_EXCERPT_CHARS],
            title=title,
        )
        for r, (last_content, title) in zip(rows, listed, strict=True)
    ]
    project_rows(threads, ConversationThreadSummary, input.fields, always=frozenset({"thread_id"}))
    return ConversationThreadsOutput(threads=threads)


# The summarizer's prompt budget, in characters of `role: content` lines.
_COMPACT_TRANSCRIPT_CHARS = 16000
# What folded earlier summaries may add to it, all of them together: a summary is at
# most 600 tokens, and normally only the one the last run wrote is in the window.
_FOLDED_SUMMARY_CHARS = 4000


def _fitting_prefix(lines: list[str], cap: int) -> int:
    """How many leading lines fit in `cap` characters joined by newlines;
    at least one, so a single oversized message is still compacted (clipped)."""
    used = 0
    for i, line in enumerate(lines):
        used += len(line) + (1 if i else 0)
        if used > cap:
            return max(1, i)
    return len(lines)


def _compaction_window(
    lines: list[str], is_summary: list[bool], stale: list[bool]
) -> tuple[list[int], str]:
    """`(replaced, transcript)`: the indices of the leading candidate lines the summary
    replaces, and the prompt transcript. `stale` marks summaries to replace unread;
    `_window_of` keeps that true only while every source is replaced."""
    # Leading summaries fold in free while each fits what is left of the allowance
    # whole. One that does not stays live and out of the prompt (tombstoning it would
    # drop text the summarizer never read), and the window still reaches the first
    # new turn. A stale summary is replaced unread: its sources, replaced too, say all
    # it says.
    k, allowance, read, dropped = 0, _FOLDED_SUMMARY_CHARS, [], []
    while k < len(lines) and is_summary[k]:
        if stale[k]:
            dropped.append(k)
        elif len(lines[k]) <= allowance:
            allowance -= len(lines[k])
            read.append(k)
        k += 1
    fit = k + _fitting_prefix(lines[k:], _COMPACT_TRANSCRIPT_CHARS)
    turns = "\n".join(lines[k:fit])[:_COMPACT_TRANSCRIPT_CHARS]
    transcript = "\n".join(part for part in (*(lines[i] for i in read), turns) if part)
    return sorted([*read, *dropped, *range(k, fit)]), transcript


def _window_of(candidates: list[dict[str, Any]], is_summary: list[bool]) -> tuple[list[int], str]:
    """`_compaction_window` over the candidate rows. A summary is stale when a failed run
    could have left it: its sources are all among the candidates (so all live), and its
    `ts` is the earliest of theirs. It stays stale only while this window replaces every
    source; otherwise it is read like any other summary, so no source loses its cover."""
    lines = [f"{r['role']}: {r['content']}" for r in candidates]
    sources = [set(_compacted_from(r)) for r in candidates]
    ts_of = {str(r["msg_id"]): r["ts"] for r in candidates}
    stale = [
        bool(s) and s <= ts_of.keys() and r["ts"] == min(ts_of[i] for i in s)
        for r, s in zip(candidates, sources, strict=True)
    ]
    while True:
        replaced, transcript = _compaction_window(lines, is_summary, stale)
        covered = {str(candidates[i]["msg_id"]) for i in replaced}
        uncovered = [i for i in replaced if stale[i] and not sources[i] <= covered]
        if not uncovered:
            return replaced, transcript
        for i in uncovered:
            stale[i] = False


def _compacted_from(row: Mapping[str, Any]) -> list[str]:
    """The msg_ids a compaction summary replaced, from its metadata.compacted_from
    list; empty for any other turn. A summary is a system turn with a non-empty list,
    the same test `_peer_copies` applies in SQL."""
    if row.get("role") != "system":
        return []
    ids = metadata_object(row.get("metadata")).get("compacted_from")
    return [str(i) for i in ids] if isinstance(ids, list) else []


def _compaction_candidates(
    turns: list[dict[str, Any]], min_to_compact: int
) -> tuple[list[dict[str, Any]], list[bool]]:
    """The turns before `keep_recent` that compaction may summarize, oldest first, and
    for each whether it is an earlier summary.

    A saved turn is the user's explicit choice to keep that message findable: it stays
    verbatim, never folded into a summary and tombstoned. A turn that reads as high
    is never sent to the summarizer: it stays live, out of the window, and out of search
    (it has no embedding row). Nor is a turn the request's label scope hides, or one
    its thread's derived shadow holds (`admitted`): the summary row carries no label, so
    that turn stays live and verbatim. The sensitivity check stops once the window is full and
    `min_to_compact` new turns are kept: later turns never reach the summarizer.
    Summaries before the first new turn are not counted toward the window; every turn
    from the first new one on is."""
    candidates = []
    is_summary = []
    kept_chars = 0
    new_turns = 0
    counting = False
    for r in turns:
        window_full = kept_chars > _COMPACT_TRANSCRIPT_CHARS
        if window_full and new_turns >= min_to_compact:
            break
        if r.get("is_saved") or not r["admitted"] or reads_high(str(r["content"])):
            continue
        summary = bool(_compacted_from(r))
        candidates.append(r)
        is_summary.append(summary)
        if not summary:
            new_turns += 1
        counting = counting or not summary
        if counting:
            kept_chars += len(f"{r['role']}: {r['content']}") + 1
    return candidates, is_summary


async def _tombstone_heads(
    input: ConversationCompactInput,
    rows: list[dict[str, Any]],
    msg_ids: set[str],
    summary_msg_id: str,
    now: datetime,
) -> set[str]:
    """Under the Postgres authority, the compaction's tombstones as heads, in
    `tombstone_messages`' order: the embeddings, the turns, the embeddings again. Returns
    the msg_ids tombstoned, which leave out a turn saved since the window was read; a
    publication that has not landed answers PUBLICATION_PENDING once the second
    embeddings pass is done."""
    from server.knowledge.store import conversations as conversation_repo

    org, namespace, agent, thread_id = input.org, input.namespace, input.agent, input.thread_id
    ids = sorted(msg_ids)
    await conversation_repo.tombstone_embeddings(
        org, namespace, agent, thread_id, msg_ids=ids, when=now
    )
    taken, pending = await state_tombstones.tombstone(
        org,
        namespace,
        [
            (thread_id, agent, str(r["msg_id"]), r["ts"])
            for r in rows
            if str(r["msg_id"]) in msg_ids
        ],
        at=now,
        summary_msg_id=summary_msg_id,
    )
    await conversation_repo.tombstone_embeddings(
        org, namespace, agent, thread_id, msg_ids=ids, when=now
    )
    if pending is not None:
        raise pending
    return {key[2] for key in taken}


async def _replay_pending(input: ConversationCompactInput, rows: list[dict[str, Any]]) -> None:
    """Under the Postgres authority, PUBLICATION_PENDING for a replay of a compaction whose
    tombstones have not landed: it reads their turns as live and would summarize them
    again."""
    if not pg.enabled():
        return
    older = rows[: max(len(rows) - input.keep_recent, 0)]
    await state_publish.replayed(
        input.org,
        input.namespace,
        [(input.thread_id, input.agent, str(r["msg_id"])) for r in older],
    )


async def _as_heads_hold(
    input: ConversationCompactInput, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Under the Postgres authority, the thread's live turns as their heads hold them now,
    one Postgres read: the projection may not have a save's or a tombstone's publication
    yet. A turn whose head is tombstoned is left out; a head's saved flag and saver
    replace what the projection gave."""
    from server.knowledge.store import pg_conversation_states as states

    if not pg.enabled():
        return rows

    def key(r: Mapping[str, Any]) -> tuple[str, str, tuple[str, str, str]]:
        return input.org, input.namespace, (input.thread_id, input.agent, str(r["msg_id"]))

    heads = await states.read_by_keys([key(r) for r in rows if not pg.unstorable(key(r))])
    out = []
    for r in rows:
        head = heads.get(key(r))
        if head is None:
            out.append(r)
        elif head.tombstoned_at is None:
            user = head.user_id if head.user_id not in ("-", "") else r["user_id"]
            out.append({**r, "is_saved": head.is_saved, "user_id": user})
    return out


async def _tombstone_window(
    input: ConversationCompactInput,
    rows: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    summaries: list[bool],
    summary_msg_id: str,
    now: datetime,
) -> int:
    """Tombstone the window's turns under the thread's saved-message lock and count the
    turns summarized, an earlier summary in the window not counted. Under the Postgres
    authority only the turns the heads took count: one saved since the window was read
    stays live."""
    from server.knowledge.store import conversations as conversation_repo

    ids = {str(r["msg_id"]) for r in candidates}
    async with conversation_repo.saved_message_write_lock(
        input.org, input.namespace, input.thread_id
    ):
        if not pg.enabled():
            await conversation_repo.tombstone_messages(
                input.org, input.namespace, input.agent, input.thread_id, sorted(ids), when=now
            )
            return summaries.count(False)
        taken = await _tombstone_heads(input, rows, ids, summary_msg_id, now)
    pairs = zip(summaries, candidates, strict=True)
    return sum(not summary and str(r["msg_id"]) in taken for summary, r in pairs)


async def _compaction_rows(input: ConversationCompactInput) -> list[dict[str, Any]]:
    """The thread's live turns in the caller's write reach (`_write_reach`), as their heads
    hold them, once a replay's pending publication and a failed run's embeddings are
    settled."""
    from server.knowledge.store import conversations as conversation_repo

    org, namespace, agent, thread_id = input.org, input.namespace, input.agent, input.thread_id
    reach = await _write_reach(org, namespace)
    rows = await conversation_repo.live_messages(org, namespace, agent, thread_id, reach=reach)
    await _replay_pending(input, rows)
    rows = await _as_heads_hold(input, rows)
    # A run that failed after tombstoning its turns leaves their embeddings to a retry,
    # whose window no longer holds those turns: the turns this agent's live summaries
    # name that are not live for it get an embeddings pass first. This pass leaves a
    # replaced turn that is still live alone (a run failed at or before the messages
    # mutation; the resent window replaces it), and a row a peer still holds survives.
    live_ids = {str(r["msg_id"]) for r in rows}
    replaced_earlier = sorted({mid for r in rows for mid in _compacted_from(r)} - live_ids)
    if replaced_earlier:
        async with conversation_repo.saved_message_write_lock(org, namespace, thread_id):
            await conversation_repo.tombstone_embeddings(
                org, namespace, agent, thread_id, msg_ids=replaced_earlier, when=naive_utc_now()
            )
    return rows


@staged("compact")
async def handle_conversation_compact(input: ConversationCompactInput) -> ConversationCompactOutput:
    """LLM-summarize the oldest turns before the last `keep_recent` that fit the prompt
    (`_compaction_window`), write the summary as one embedded system message, then
    tombstone the originals and their embeddings.

    The summary row's metadata.compacted_from = [msg_ids] marks it as a summary: a
    later run folds it into its window, and a window of nothing but summaries is
    already compacted. A summary that cannot be embedded compacts nothing
    (`reason="embed-failed"`). A turn that reads as high is left out of the
    window and stays live; a summary that reads as high anyway compacts nothing
    (`reason="summary-high-sensitivity"`). Under LOOM_LLM_PROVIDER=none no model writes
    a summary, so nothing is read or written (`reason="llm-disabled"`).

    The turns are those of the caller's write reach (`_write_reach`): where they read only
    their own sessions and administer nothing, only their own turns are read, summarized
    and tombstoned, and a thread with none of them answers as one with no turn
    (`reason="nothing-to-compact"`), with no summarizer call.
    """
    import uuid as _uuid

    from server.knowledge.store import conversations as conversation_repo
    from server.llm.client import get_llm_client
    from server.memory.app import extraction_policy
    from server.memory.domain.extraction_policy import with_policy
    from server.settings import settings

    if settings.llm_disabled():
        return ConversationCompactOutput(
            compacted=False, messages_summarized=0, reason="llm-disabled"
        )
    rows = await _compaction_rows(input)
    if len(rows) <= input.keep_recent:
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="nothing-to-compact",
        )

    # The sensitivity check reads each candidate turn whole, so it runs off the event loop.
    candidates, is_summary = await asyncio.to_thread(
        _compaction_candidates, rows[: -input.keep_recent], input.min_to_compact
    )
    if not candidates:
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="nothing-to-compact",
        )
    # A re-run: an earlier summary sits where the turns it replaced began, so it is
    # the oldest live row and falls among the candidates. A window of nothing but
    # earlier summaries has no new turn to compact.
    if all(is_summary):
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="already-compacted",
        )
    # An earlier summary in the window is not a new turn: it counts toward neither
    # min_to_compact nor messages_summarized.
    if is_summary.count(False) < input.min_to_compact:
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="below-min-to-compact",
        )

    replaced, transcript = _window_of(candidates, is_summary)
    candidates = [candidates[i] for i in replaced]
    candidate_ids = {str(r["msg_id"]) for r in candidates}

    llm = get_llm_client()
    # The summary replaces the turns it covers in search, so it follows the
    # operator's extraction policy as extraction does.
    system_prompt = with_policy(
        "You are a conversation-history summarizer. Produce a tight "
        "third-person summary of the conversation below, preserving: "
        "named entities, decisions made, open questions, and any "
        "promises or commitments. Drop pleasantries and filler. "
        "Target 200-400 words. No markdown headers. No bullet lists.",
        await extraction_policy.effective(input.org, input.namespace),
    )
    result = await llm.complete(
        system=system_prompt,
        user=f"Conversation excerpt:\n\n{transcript}",
        max_tokens=llm_max_tokens("conversation_compact"),
    )
    summary_text = (result.text or "").strip()
    if not summary_text:
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="summarizer-empty",
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
        )

    # A summary that reads as high is never embedded, so it is refused before
    # anything is written. The window does not change while its turns stay live, so a
    # retry resends the same transcript and most likely gets the same refusal.
    if reads_high(summary_text):
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="summary-high-sensitivity",
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
        )
    summary_msg_id = f"compact-{_uuid.uuid4().hex[:12]}"
    # The summary is what search finds once the turns it replaces are tombstoned, so
    # it is embedded before the summary or any turn's tombstone is written; without a
    # vector there is no summary and no turn is tombstoned.
    embedded = await _embed_turn(
        summary_text,
        org=input.org,
        namespace=input.namespace,
        thread_id=input.thread_id,
        msg_id=summary_msg_id,
    )
    if embedded.error:
        return ConversationCompactOutput(
            compacted=False,
            messages_summarized=0,
            reason="embed-failed",
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
        )
    # The summary restates these messages, so it carries their user_id:
    # erasure-by-user tombstones on user_id alone, and a '-' summary would
    # outlive the erased user's messages. A mixed-user window takes the most
    # frequent user; run_id is kept only when the window is one run.
    from collections import Counter

    users = Counter(str(r.get("user_id") or "-") for r in candidates)
    del users["-"]
    summary_user_id = users.most_common(1)[0][0] if users else "-"
    runs = {str(r.get("run_id") or "-") for r in candidates}
    summary_run_id = runs.pop() if len(runs) == 1 else "-"
    # The summary belongs to the window's one writer; a window of several writers'
    # turns, or of turns written before writers were recorded, is nobody's ('').
    writers = {str(r.get("writer") or "") for r in candidates}
    summary_writer = writers.pop() if len(writers) == 1 else ""
    now = naive_utc_now()
    # Place the summary where the originals were so reads see it in order.
    earliest_ts = candidates[0]["ts"]

    summary = conversation_repo.MessageInsert(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        thread_id=input.thread_id,
        msg_id=summary_msg_id,
        role="system",
        content=summary_text,
        user_id=summary_user_id,
        run_id=summary_run_id,
        metadata=json.dumps(
            {
                "compacted_from": sorted(candidate_ids),
                "compacted_at": now.isoformat(),
                "llm_provider": llm.provider,
                "llm_model": llm.model,
            }
        ),
        # The summary text's length, as a caller reports a turn's: the call's tokens_out
        # also counts hidden reasoning and any re-sent request.
        tokens=get_embedder().count_tokens(summary_text),
        ts=earliest_ts,
        writer=summary_writer,
    )
    await conversation_repo.append(summary)
    await _store_embedding(summary, embedded)
    summarized = await _tombstone_window(
        input, rows, candidates, [is_summary[i] for i in replaced], summary_msg_id, now
    )
    return ConversationCompactOutput(
        compacted=True,
        messages_summarized=summarized,
        summary_msg_id=summary_msg_id,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
    )
