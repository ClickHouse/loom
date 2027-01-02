"""Erasure steps for memory itself and the tables written beside it: the
memory, embedding, working-memory and shared rows, chunks, versions, derived
facts, reinforcement, procedure runs, session outcomes, term aggregates and
spelling counts, raw evidence, the events scrub and the code index of a code
namespace."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Sequence,
)
from datetime import datetime, timedelta
from functools import partial
from itertools import groupby
from typing import Any, Final, NamedTuple

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import leases, object_store, pg
from server.core.audit_label import unread_labels_sql
from server.core.background import gather_or_cancel
from server.core.ch import class_timeout_s, decision_reads, sequential_reads, statement_timeout
from server.core.ch_errors import error_code
from server.core.ch_params import (
    chunks,
    chunks_multi,
    fits,
    none_of,
    one_of_by_statement,
    pair_widths,
    rendered_width,
    spelled,
)
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.naming import shadow_of
from server.core.principals import HUMAN_PREFIX, PROCESS_PREFIX
from server.core.repo_base import _CHClient, _default_client
from server.core.schema.preflight import ACCESS_DENIED, lacks
from server.core.state_keys import org_parts, scope_of
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import COPY_FILL_LIMIT_SECONDS
from server.erasure.domain.scopes import (
    ERASED,
    ERASURE_ACTOR,
    MEMORY_ACTS,
    MEMORY_PRINCIPALS,
    RESOLVER,
    WRITER,
)
from server.erasure.domain.step_claims import StepClaimBusy, step_holder
from server.erasure.store import memory_names
from server.erasure.store import steps_held as held_steps
from server.erasure.store import steps_labels as label_steps
from server.erasure.store import steps_pg as pg_steps
from server.erasure.store.ledger import open_user_erasures
from server.erasure.store.mutations import (
    count_then_mutate,
    current_doc_filter,
    current_saga,
    delete_scoped,
    doc_filter_sql,
    namespaces_of,
    ns_list_predicate,
    recorded_at,
    run_keeper_delete,
    run_lightweight_delete,
    tombstone_scoped,
)
from server.erasure.store.predicates import (
    CENTROIDS_NS_EQ,
    CHANGE_REQUEST_DECIDED,
    CHANGE_REQUEST_PERSON,
    CHUNK_KEYS_IN,
    CONSOLIDATED_IN,
    EVENT_AUDIENCE_USER,
    EVENT_CARRIED_BY_USER,
    EVENT_SUBJECT_USER,
    EVENT_USER_FORMS,
    JOB_PERSON,
    NO_CHUNK_USER,
    NS_EQ,
    NS_IN,
    ORG_NS,
    ORG_UID,
    PARENT_KEYS_IN,
    PROMOTED_FROM_USER,
    RESOLVED_BY_USER,
    RESOLVER_ERASED,
    RESOLVER_SCRUB,
    SHARED_VERSION_BEFORE,
    SPEAKER_EVENT_SQL,
    SPEAKER_NAMES,
    SUGGESTION_ERASED,
    SUGGESTION_FPS,
    SUGGESTION_PERSON,
    SUMMARY_CHUNKS_IN,
    UID,
    USER_SUMMARY_IDS,
    memory_act,
    resolver_pattern,
    table_session_pred,
)
from server.erasure.store.scope_reads import (
    consolidated_slices,
    hashes,
    slices_or_one_empty,
    under_targets,
    user_key_pairs,
    user_summary_rows,
)
from server.knowledge.domain.chunk_terms import CHUNK_ROWS, FENCE_SECONDS, TERM_ROWS, TERMS
from server.knowledge.domain.ingest_states import OPEN_STATES
from server.knowledge.domain.label_heads import TABLE as LABEL_HEADS_TABLE
from server.knowledge.domain.owed_originals import (
    INGESTION_SHAS,
    JOB_SHAS,
    NEEDS_ORIGINAL,
    OPEN_JOB,
    OWED_SHAS,
)
from server.knowledge.domain.vector_copy import CopyRows
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain import spelling_rollup_sql
from server.memory.domain.change_requests import TABLE as CHANGE_REQUESTS_TABLE
from server.memory.domain.code_link_keys import (
    IDENTITY,
    LINK_KEY,
    REF_KEY,
    RESCAN_PREFIX,
    SEQ_PREFIX,
    rescan_key,
    seq_key,
)
from server.memory.domain.entity_identity import PERSON_KINDS
from server.memory.domain.link_suggestions import JOBS_TABLE, REJECTIONS_TABLE
from server.memory.domain.link_suggestions import TABLE as SUGGESTIONS_TABLE
from server.memory.domain.refusals import CAPTURE_SKEW_S
from server.memory.domain.trust import names_user
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.observability.event_args import (
    _MAX_IDENT_CHARS,
    IDENTIFIER_KEYS,
    RESULT_PREFIX,
    TEXT_KEYS,
    UNPLACED_ROW_KEYS,
    WITHHELD_KEY,
)
from server.settings import settings

log = logging.getLogger(__name__)


async def purge_code_index_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    code_tables: Callable[[_CHClient], Awaitable[list[str]]],
    refresh_views: Callable[[_CHClient], Awaitable[list[str]]],
    ch: _CHClient | None = None,
) -> int:
    """The repository index of a code namespace leaves with the namespace.
    Every `loom.code_*` table keyed by (org, namespace) — `code_tables` reads
    them from the live schema, so a newly added table is purged without a code
    change, and also includes tables mapped via `LOOM_CODE_VECTOR_TABLES` —
    through the saga's count-then-mutate: a lightweight delete on the two
    wide content tables, a plain mutation on the rest, each awaited by its tag. A
    memory namespace pays one keyed count() per table and issues nothing. When rows
    went, `refresh_views` rebuilds the tables a refreshable view derives from them.
    Returns rows removed."""
    ch = ch or _default_client()
    total = 0
    for table in await code_tables(ch):
        total += await count_then_mutate(
            table,
            count_where=ORG_NS,
            mutation="DELETE",
            mutation_where=ORG_NS,
            params={"org": org, "ns": namespace},
            final=False,
            ch=ch,
        )
    # the tables a refreshable view rebuilds from the ones purged above
    if total:
        await refresh_views(ch)
    return total


async def delete_scip_parts_by_namespace(org: str, namespace: str | Sequence[str]) -> None:
    """Every part of the scope's compiler-tier uploads kept in the document bucket, under
    the Postgres authority: listed under each namespace's prefix, whatever job named it.
    `pg_cell_jobs.delete` has refused while a job kept its parts under another bucket or
    prefix, then deleted the jobs and waited out their upload leases with the insert
    bound, so a put still running then lands before this lists, or deletes its own object.
    None with no bucket configured, and none under ClickHouse-only."""
    bucket = object_store.scip_bucket()
    if not bucket:
        return
    names = namespaces_of(namespace)
    await object_store.delete_under(
        bucket,
        [object_store.scip_namespace_prefix(org, n) for n in names],
        owned=lambda key: object_store.in_scip_scope(key, org, names),
    )


async def tombstone_memory_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """A tombstone, not a delete: the steps after this one find what the user's memories
    fed by their keys, read from these rows. `memory.retire` deletes them after those
    steps, and counts them then."""
    await tombstone_scoped("loom.memory", org=org, scope_where=UID, params={"uid": user_id}, ch=ch)
    return 0


async def delete_embeddings_by_user(
    org: str,
    user_id: str,
    *,
    tombstoned_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    return await delete_scoped(
        "loom.memory_embeddings",
        org=org,
        scope_where=UID,
        params={"uid": user_id},
        tombstoned_by=tombstoned_by,
        ch=ch,
    )


async def delete_working_memory_by_user(
    org: str,
    user_id: str,
    *,
    tombstoned_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    return await delete_scoped(
        "loom.working_memory",
        org=org,
        scope_where=UID,
        params={"uid": user_id},
        tombstoned_by=tombstoned_by,
        ch=ch,
    )


# The keys of a ledger row's `args` whose entries an erasure rewrites: an identifier key
# that `UNPLACED_ROW_KEYS` does not class as a measurement, a count, a flag, a mode or a
# fixed word; a text key (a digest and a length); and the names of the last three of the
# four sets below. Each stands under its own name and under the result prefix. The entry
# under `source_id`, the first set, is the ledger's own, the source a request proved or a
# worker pass ran for, never an argument of the call, and stays as written: the cost
# reports and a source's spend group by it. A key that leaves `IDENTIFIER_KEYS` or
# `TEXT_KEYS` leaves this list, and an entry derived from an answer or the request's work,
# or one the ledger adds itself, is kept unless one of the sets names it.
_ARGS_KEPT = frozenset({"source_id"})
# What the ledger writes itself: the digest of the call's arguments, the length of each
# text it withheld, the first line of a failed call's message, and the cause its client
# declared for a recall, a command or the end of a path.
_ARGS_LEDGER = frozenset({"_sha256", WITHHELD_KEY, "error", "recall_cause"})
# The entries derived from the request's work or from an answer that hold document
# addresses or set names, and the hash an answer held of a stored text.
_ARGS_WORK = frozenset({"marked_sections", "document_sections", "doc_sets", "content_sha256"})
# The names `UNPLACED_ROW_KEYS` keeps that some op fills with a text, a key or names: the
# digest of a text sent as an outcome, the key of a memory, a word its writer chose,
# member names, the keys of proposals, a commit or the namespaces of a service, or the
# agent of a scope (`tests/unit/test_ledger_scrub_args.py` holds the fields of every op
# to this set).
_ARGS_NAMED = frozenset(
    {"outcome", "premise_conflict", "kind", "role", "removed", "proposed", "as_of", "scope"}
)
_ARGS_NAMES = (
    (IDENTIFIER_KEYS - UNPLACED_ROW_KEYS) | TEXT_KEYS | _ARGS_LEDGER | _ARGS_WORK | _ARGS_NAMED
) - _ARGS_KEPT
ARGS_SCRUB_KEYS: tuple[str, ...] = tuple(
    sorted(_ARGS_NAMES | {RESULT_PREFIX + name for name in _ARGS_NAMES})
)
_ARGS_SCRUB_IN = ", ".join(f"'{k}'" for k in ARGS_SCRUB_KEYS)
# The labels a ledger row carries once an erasure took what they named (`row_labels`, the
# entry of the row its call was filed through: a per-item decision's key, or a label entry
# that can name a person): an entry no reader is served, never an empty value, which would
# serve the row to every reader.
_UNREAD_LABELS = unread_labels_sql()
# What a row pointed at: the memory_key column, the listed entries of the args map and the
# row's labels, rewritten in place. An empty one stays empty, so "none" stays
# distinguishable from "rewritten". The map keeps its keys and every entry the list does
# not name.
_EVENT_REFS_SCRUB = (
    f"memory_key = if(memory_key = '', '', '{ERASED}'), "
    f"args = mapApply((k, v) -> (k, if(k IN ({_ARGS_SCRUB_IN}) AND v != '', "
    f"'{ERASED}', v)), args), "
    f"row_labels = if(row_labels = '', '', {_UNREAD_LABELS})"
)
# The entries that hold a user by value, on the request side and the result side.
_ARGS_USER = frozenset({"subject", "read_user_id"})
ARGS_USER_KEYS: tuple[str, ...] = tuple(
    sorted(_ARGS_USER | {RESULT_PREFIX + name for name in _ARGS_USER})
)
_ARGS_USER_IN = ", ".join(f"'{k}'" for k in ARGS_USER_KEYS)
# An entry holds an identifier longer than the ledger's bound cut: its first characters
# and `…` (`event_args._clip`). Each form is matched whole, and cut as the ledger
# stores a longer one.
_FORMS_AS_STORED = (
    f"arrayConcat({EVENT_USER_FORMS}, arrayMap(f -> if(lengthUTF8(f) > {_MAX_IDENT_CHARS}, "
    f"concat(substringUTF8(f, 1, {_MAX_IDENT_CHARS - 1}), '…'), f), {EVENT_USER_FORMS}))"
)
# An entry `(k, v)` of a row's `args` that names the user: its value is a spelling that
# names the user and nobody else (`naming`), alone or after `user:`, as stored.
_ENTRY_NAMES_USER = f"k IN ({_ARGS_USER_IN}) AND has({_FORMS_AS_STORED}, lowerUTF8(v))"
# A row's labels that name the user: a string of their JSON is such a spelling, in any
# letter case. Labels an erasure already rewrote are not taken again.
_LABELS_NAME_USER = (
    f"row_labels != '' AND row_labels != {_UNREAD_LABELS} AND arrayExists(f -> "
    f"position(lowerUTF8(row_labels), concat('\"', f, '\"')) > 0, {EVENT_USER_FORMS})"
)
# A row an erasure of a build that knows no labels scrubbed: a column it rewrote to
# `<erased>` beside labels it left, a decision's key or an entry that can name the person
# (a rolling upgrade's older build). Every user or person erasure takes such rows again
# and rewrites their labels alone; the rest of each was scrubbed then.
_LABELS_LEFT = (
    f"row_labels != '' AND row_labels != {_UNREAD_LABELS} AND (user_id = '{ERASED}' "
    f"OR subject = '{ERASED}' OR audience = '{ERASED}' OR impersonated_by = '{ERASED}')"
)
# The user's own call (by `user_id`, as the end user `user:<user_id>`, or by a subject
# that names them), a call answered to them, or a call their token carried.
_USER_BY_COLUMN = (
    f"(user_id = {{uid:String}} OR subject = {{p:String}} OR {EVENT_AUDIENCE_USER} "
    f"OR {EVENT_SUBJECT_USER} OR {EVENT_CARRIED_BY_USER})"
)
# A user erasure's ledger rows: those, a call of another caller with an entry or labels
# that name the user, and the rows of the org an older build's erasure left labels on.
_USER_EVENTS = (
    f"org = {{org:String}} AND ({_USER_BY_COLUMN} "
    f"OR mapExists((k, v) -> {_ENTRY_NAMES_USER}, args) OR {_LABELS_NAME_USER} "
    f"OR {_LABELS_LEFT})"
)
# The user erasure's. A row a column selects loses what it pointed at, its labels too; a
# row selected by an entry or its labels alone loses the entries that name the user, the
# digest of its arguments and labels that name the user, and keeps its caller's `user_id`
# and `subject`, its `memory_key` and every other entry. A row an older build's erasure
# left labels on loses them, and the digest it lost then.
_USER_EVENTS_SCRUB = (
    f"UPDATE user_id = if(user_id = {{uid:String}} OR subject = {{p:String}}, "
    f"'{ERASED}', user_id), "
    f"memory_key = if({_USER_BY_COLUMN} AND memory_key != '', '{ERASED}', memory_key), "
    f"args = mapApply((k, v) -> (k, if((({_USER_BY_COLUMN} AND k IN ({_ARGS_SCRUB_IN})) "
    f"OR ({_ENTRY_NAMES_USER}) OR k = '_sha256') AND v != '', '{ERASED}', v)), args), "
    f"subject = if(subject = {{p:String}} OR {EVENT_SUBJECT_USER}, '{ERASED}', subject), "
    f"impersonated_by = if({EVENT_CARRIED_BY_USER}, '{ERASED}', impersonated_by), "
    f"audience = if({EVENT_AUDIENCE_USER}, '{ERASED}', audience), "
    f"row_labels = if(row_labels != '' AND ({_USER_BY_COLUMN} OR {_LABELS_NAME_USER} "
    f"OR {_LABELS_LEFT}), {_UNREAD_LABELS}, row_labels)"
)


# Both physical streams of the ledger: a request that touched a mirror writes its row to
# the private one only.
EVENT_TABLES = ("loom.agent_events", "loom.agent_events_private")


async def scrub_events_by_user(
    org: str,
    user_id: str,
    spellings: Sequence[str],
    naming: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Replace user_id with '<erased>' on both physical event streams, and the
    `memory_key` column and the entries of `args` under the keys of `ARGS_SCRUB_KEYS`; on
    an end user's own calls, the `subject` that names them (`user:<user_id>`) too. A call
    made with a token whose `subject` is one of `naming`, or carried for them, loses the
    `subject` that is one of `naming` in any letter case and what it pointed at, and
    keeps a `user_id` that is not the user's id; a `subject` that starts with `user:` is
    matched by the id alone. A call a token of the user's carried for another subject
    loses the `impersonated_by` that is one of `naming` and what it pointed at, and keeps
    that subject; a row whose `subject` is another end user's keeps its
    `impersonated_by`, the issuer of its token. A call another caller made and answered
    to them loses the `audience` that names them under one of `spellings` (the user's,
    lower-cased) and what it pointed at, since what it read was read for them, and keeps
    its caller's `user_id` and `subject`. Any other call of the org with an entry under a
    key of `ARGS_USER_KEYS` whose value is one of `naming`, alone or after `user:`, whole
    or cut as the ledger stores a long identifier, loses each such entry and the digest
    of its arguments, and keeps its caller's `user_id` and `subject`, its `memory_key`
    and every other entry. `naming` holds the spellings that name the user and nobody
    else, lower-cased: a `subject` holds what a token carries and an entry what its
    caller typed, and one under a spelling another account holds stays as written.
    Preserves aggregate cost rollups; removes the identity and what it pointed at. Then
    the user's rows of the hourly spend rollup (`_delete_spend`), which hold the user_id
    in their sort key."""
    ch = ch or _default_client()
    params = {
        "org": org,
        "uid": user_id,
        "p": "user:" + user_id,
        "spellings": list(spellings),
        "naming": list(naming),
    }
    total = 0
    # Each count reads the `args` of every row of the org: the DDL class's deadline, as a
    # delete's.
    with statement_timeout(class_timeout_s("ddl")):
        for table in EVENT_TABLES:
            total += await count_then_mutate(
                table,
                count_where=_USER_EVENTS,
                mutation=_USER_EVENTS_SCRUB,
                mutation_where=_USER_EVENTS,
                params=params,
                final=False,
                ch=ch,
            )
    return total + await _delete_spend(ch, _USER_SPEND, {"org": org, "uid": user_id})


# A person erasure's ledger rows (`speaker.receipts`): those that name the person by an
# identifier that is no Loom user id, under `sp` (lower-cased), as the end user, the
# person a trusted caller acted for or the audience, in the scope's namespaces and their
# mirrors, and name no other Loom user (`SPEAKER_EVENT_SQL`). The rows stay for cost, as
# a user's do.
SPEAKER_EVENTS = f"org = {{org:String}} AND {NS_IN} AND {SPEAKER_EVENT_SQL}"
# The rows the person erasure scrubs: those, and the rows in the same namespaces an older
# build's erasure left labels on, whose columns and entries that scrub already rewrote.
_SPEAKER_SCRUBBED = f"org = {{org:String}} AND {NS_IN} AND ({SPEAKER_EVENT_SQL} OR {_LABELS_LEFT})"
# The person's rows of the hourly spend rollup in those namespaces.
SPEAKER_SPEND = f"org = {{org:String}} AND {NS_IN} AND scope = 'u' AND {spelled('user_id', 'sp')}"
# Each identity column that names the person, and what the row pointed at. A column that
# names someone else keeps its value: a matched row names no Loom user, but it may name a
# bot or the trusted caller. A `subject` names the person bare or as their end-user token's
# `user:<s>`, as `SPEAKER_EVENT_SQL` matches it.
_SPEAKER_EVENTS_SCRUB = (
    f"UPDATE user_id = if({spelled('user_id', 'sp')}, '{ERASED}', user_id), "
    f"{_EVENT_REFS_SCRUB}, "
    f"subject = if(has({SPEAKER_NAMES}, lowerUTF8(subject)), '{ERASED}', subject), "
    f"audience = if(has({SPEAKER_NAMES}, lowerUTF8(audience)), '{ERASED}', audience)"
)


async def scrub_speaker_events(
    org: str,
    namespaces: Sequence[str],
    spellings: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """`scrub_events_by_user`'s scrub over the rows `SPEAKER_EVENTS` takes: the `user_id`,
    `subject` and `audience` that name the person and what each row pointed at, with the
    labels an older build's erasure left in those namespaces (`_SPEAKER_SCRUBBED`), then
    the person's rows of the hourly spend rollup in `namespaces`. No spelling or no
    namespace: no statement."""
    if not spellings or not namespaces:
        return 0
    ch = ch or _default_client()
    params = {"org": org, "ns": list(namespaces), "sp": list(spellings)}
    total = 0
    for table in EVENT_TABLES:
        total += await count_then_mutate(
            table,
            count_where=_SPEAKER_SCRUBBED,
            mutation=_SPEAKER_EVENTS_SCRUB,
            mutation_where=_SPEAKER_SCRUBBED,
            params=params,
            final=False,
            ch=ch,
        )
    return total + await _delete_spend(ch, SPEAKER_SPEND, params)


# A named user's rows of the hourly spend rollup.
_USER_SPEND = "org = {org:String} AND scope = 'u' AND user_id = {uid:String}"
# SYSTEM WAIT VIEW's answer when the latest refresh failed: none is running then either.
_REFRESH_FAILED = 730


class RefreshGrantMissing(Exception):
    """The ClickHouse user lost SYSTEM REFRESH VIEW after boot."""


async def _wait_refresh(ch: _CHClient, view: str) -> None:
    """Wait until `view`'s running refresh, if any, has finished: a pass that read rows
    before the step's scope left them has committed by then."""
    try:
        await ch.execute(f"SYSTEM WAIT VIEW {view}")
    except DatabaseError as e:
        if error_code(e) == ACCESS_DENIED:
            # Boot checks the grant, so it was revoked since. The message names the
            # GRANT, not the erased user or org; the ledger keeps only the class name.
            reason = lacks(settings.ch_user, "SYSTEM REFRESH VIEW").reason
            raise RefreshGrantMissing(reason) from e
        if error_code(e) != _REFRESH_FAILED:
            raise


async def _delete_spend(ch: _CHClient, where: str, params: dict[str, Any]) -> int:
    """Delete the spend rollup rows `where` takes once every refresh that read their events
    before the scrub has finished (docs/architecture/cost-budgets.md, "Erasure")."""
    await _wait_refresh(ch, "loom.agent_spend_hourly_refresh")
    # The refresh may have committed on another replica: count with sequential
    # consistency, or a stale count of 0 skips the delete.
    with sequential_reads():
        return await count_then_mutate(
            "loom.agent_spend_hourly",
            count_where=where,
            mutation="DELETE",
            mutation_where=where,
            params=params,
            final=False,
            ch=ch,
        )


# The newest-call rows of the subjects that name a user: the end user's `user:<user_id>`,
# and each spelling that names the user and nobody else (`naming`), in any letter case,
# by the term the ledger step rewrites a `subject` by.
_LAST_SEEN_USER = f"org = {{org:String}} AND (subject = {{p:String}} OR {EVENT_SUBJECT_USER})"


async def delete_last_seen_by_user(
    org: str,
    user_id: str,
    naming: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """The newest-call rows of the subjects that name the user: `user:<user_id>`, and
    each of `naming` (the spellings that name the user and nobody else, lower-cased) in
    any letter case. A refresh that starts after the scrub reads only ledger rows newer
    than its mark, whose `subject` the scrub has rewritten by the same terms, and writes
    no row back; one that read the ledger before the scrub can, as the step's entry in
    `saga_steps.USER_STEPS` says."""
    return await count_then_mutate(
        "loom.subject_last_seen",
        count_where=_LAST_SEEN_USER,
        mutation="DELETE",
        mutation_where=_LAST_SEEN_USER,
        params={"org": org, "p": "user:" + user_id, "naming": list(naming)},
        final=False,
        ch=ch,
    )


# A shared row promoted from one of the user's memories (`PROMOTED_FROM_USER`), or from
# a summary of them, by the whole entry: a key or a session may hold slashes.
_PROMOTED_FROM_SUMMARY = "hasAny(promoted_from, {sources:Array(String)})"
_PROMOTED_FROM = f"({PROMOTED_FROM_USER} OR {_PROMOTED_FROM_SUMMARY})"


async def _promoted_slices(org: str, user_id: str, *, ch: _CHClient) -> list[dict[str, Any]]:
    """The bound values of `_PROMOTED_FROM`, a slice of the summaries at a time: those
    ClickHouse holds and, under Postgres, those the saga's Postgres pages deleted, which
    ClickHouse may never have received (`_shared_erased`)."""
    summaries = (await user_summary_rows(org, user_id, ch=ch)).sources
    if listed := (await _shared_erased(org))[1]:
        summaries = sorted({*summaries, *listed})
    return [{"uid": user_id, "sources": part} for part in slices_or_one_empty(summaries)]


async def _shared_erased(org: str) -> tuple[list[tuple[str, str, int]], list[str]]:
    """Under Postgres, the shared heads the running saga's Postgres pages removed, as
    (namespace, memory_key, version), and the entries of the summaries they deleted
    (`erasure_ledger.shared_erased`); nothing under ClickHouse or outside a saga."""
    from server.core import pg
    from server.erasure.store import mutations, pg_ledger

    saga, _ = mutations.current_saga()
    if not pg.enabled() or not saga:
        return [], []
    return await pg_ledger.shared_erased(org, saga)


# The listed keys of one namespace at or below their removed head's version.
_LISTED_KEYS = (
    "namespace = {ns:String} AND memory_key IN {keys:Array(String)} AND version <= "
    "transform(memory_key, {keys:Array(String)}, {versions:Array(UInt64)}, toUInt64(0))"
)


async def _delete_listed(table: str, org: str, *, scope_where: str = "", ch: _CHClient) -> int:
    """Under Postgres, the rows of `table` of each shared head the saga's pages removed at
    or below the head's version: one statement for each namespace's keys that fit one bound
    field. The projection then matches the gone head instead of serving an older version of
    another source."""
    by_ns: dict[str, dict[str, int]] = {}
    for ns, key, version in (await _shared_erased(org))[0]:
        by_ns.setdefault(ns, {})[key] = max(version, by_ns.get(ns, {}).get(key, 0))
    total = 0
    for ns, pins in sorted(by_ns.items()):
        pairs = sorted(pins.items())
        for part in chunks_multi(pairs, widths=pair_widths):
            total += await delete_scoped(
                table,
                org=org,
                scope_where=scope_where + _LISTED_KEYS,
                params={"ns": ns, "keys": [k for k, _ in part], "versions": [v for _, v in part]},
                ch=ch,
            )
    return total


async def delete_shared_by_user(
    org: str,
    user_id: str,
    *,
    tombstoned_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete loom.shared rows whose `promoted_from` includes a
    source-tuple repr matching this user_id.

    The repr format is `org/namespace/agent/user_id/session_id/memory_key`,
    so position 4 of the slash-split is the user_id. If ANY entry names the
    erased user, the shared row is deleted — partial-source erasure still
    requires full removal because the value may carry that user's contribution. So is
    one promoted from a summary of the user's memories.

    The copies' search rows go first, as they are found through the copies: a resumed
    saga whose checkpoint names a step that missed them still deletes them here.
    """
    ch = ch or _default_client()
    total = await delete_shared_embeddings_by_user(org, user_id, tombstoned_by=tombstoned_by, ch=ch)
    for params in await _promoted_slices(org, user_id, ch=ch):
        total += await delete_scoped(
            "loom.shared",
            org=org,
            scope_where=_PROMOTED_FROM,
            params=params,
            tombstoned_by=tombstoned_by,
            ch=ch,
        )
    if tombstoned_by is None:
        total += await _delete_listed("loom.shared", org, ch=ch)
    return total


async def tombstone_shared_by_user(org: str, user_id: str, *, ch: _CHClient | None = None) -> int:
    """Stamp `tombstoned_at` on the loom.shared rows `delete_shared_by_user` deletes by
    `_PROMOTED_FROM`, with its bound values, a slice at a time. No stamp is sent by a
    removed head's key and version (`_delete_listed`): a version of it that
    `_PROMOTED_FROM` does not match is deleted unstamped. Returns the rows counted."""
    ch = ch or _default_client()
    total = 0
    for params in await _promoted_slices(org, user_id, ch=ch):
        total += await tombstone_scoped(
            "loom.shared", org=org, scope_where=_PROMOTED_FROM, params=params, ch=ch, final=False
        )
    return total


def _versions_before(
    where: str, params: dict[str, Any], before: datetime | None
) -> tuple[str, dict[str, Any]]:
    """`where` over the history of shared copies: every version, or those stamped
    before the second `before` falls in."""
    if before is None:
        return where, params
    return f"({where} AND {SHARED_VERSION_BEFORE})", {**params, "verified_at": before}


async def delete_shared_versions_by_user(
    org: str,
    user_id: str,
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete every version of a shared copy promoted from the user's memories, or
    from a summary of them, in the history of shared copies (loom.shared_versions),
    across namespaces: the rows `shared.tombstone` matches, by the same predicate. A
    read at a past record time serves a shared copy from this history, so the rows go,
    not a tombstone. With `before`, only the versions stamped before that second: the
    step a re-verify of a completed erasure runs."""
    ch = ch or _default_client()
    total = 0
    for slice_params in await _promoted_slices(org, user_id, ch=ch):
        where, params = _versions_before(_PROMOTED_FROM, slice_params, before)
        total += await delete_scoped(
            "loom.shared_versions", org=org, scope_where=where, params=params, ch=ch
        )
    return total


async def delete_shared_embeddings_by_user(
    org: str,
    user_id: str,
    *,
    tombstoned_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete the scope='shared' embedding rows that back any shared
    memory whose source includes this user_id, or a summary of the user's memories.

    Shared embeddings don't directly carry user_id (sentinel
    agent='_shared'), so the (namespace, key) pairs of the loom.shared rows
    the same promoted_from predicate matches are read first, then named. The
    key alone would reach another namespace's shared row of the same spelling.
    """
    ch = ch or _default_client()
    total = 0
    for part in chunks(await _copy_pairs(org, user_id, ch=ch)):
        total += await delete_scoped(
            "loom.memory_embeddings",
            org=org,
            scope_where=f"scope = 'shared' AND {PARENT_KEYS_IN}",
            params={"keys": part},
            tombstoned_by=tombstoned_by,
            ch=ch,
        )
    if tombstoned_by is None:
        total += await _delete_listed(
            "loom.memory_embeddings", org, scope_where="scope = 'shared' AND ", ch=ch
        )
    return total


async def _copy_pairs(org: str, user_id: str, *, ch: _CHClient) -> list[tuple[str, str]]:
    """The (namespace, memory_key) of the shared copies `_PROMOTED_FROM` matches, sorted."""
    found: set[tuple[str, str]] = set()
    for params in await _promoted_slices(org, user_id, ch=ch):
        rows = await ch.query_all(
            "SELECT DISTINCT namespace, memory_key FROM loom.shared FINAL "
            f"WHERE org = {{org:String}} AND {_PROMOTED_FROM}",
            params={"org": org, **params},
        )
        found.update((str(r["namespace"]), str(r["memory_key"])) for r in rows)
    return sorted(found)


async def user_copy_keys(org: str, user_id: str, *, ch: _CHClient) -> list[str]:
    """The keys of the shared copies `delete_shared_by_user` deletes, the key a window
    lists a copy under: those of the copies ClickHouse holds and, under Postgres, of the
    heads the saga's Postgres pages removed (`_shared_erased`). Read as a decision: these
    keys alone select the answers the step deletes, and no census counts an answer by them."""
    with decision_reads():
        keys = {key for _, key in await _copy_pairs(org, user_id, ch=ch)}
        keys.update(key for _, key, _ in (await _shared_erased(org))[0])
    return sorted(keys)


async def delete_memory_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    return await delete_scoped(
        "loom.memory", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_embeddings_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    return await delete_scoped(
        "loom.memory_embeddings", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_shared_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every promoted row of the namespace; its `scope = 'shared'` search rows go in
    `memory_embeddings.tombstone`."""
    return await delete_scoped(
        "loom.shared", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_shared_versions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete the namespace's history of shared copies (loom.shared_versions); with
    `before`, only the versions stamped before that second."""
    where, params = _versions_before(NS_EQ, {"ns": namespace}, before)
    return await delete_scoped(
        "loom.shared_versions", org=org, scope_where=where, params=params, ch=ch
    )


async def count_shared_versions_before(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    verified_at: datetime,
    ch: _CHClient | None = None,
) -> int:
    """The rows of the history of shared copies in a completed erasure's scope that its
    bounded `shared_versions.delete` deletes: the versions stamped before `verified_at`,
    of a namespace's copies or of the copies promoted from a user's memories or from a
    summary of them. An erasure run by a build with no such step leaves them."""
    ch = ch or _default_client()
    if scope_type == "namespace":
        where, params = _versions_before(NS_EQ, {"ns": scope_value}, verified_at)
        if not isinstance(scope_value, str):  # as the step's own count rewrites it
            where = ns_list_predicate(where)
            params["ns"] = [str(x) for x in scope_value]
        counted = [(where, params)]
    else:
        # A copy promoted from the user's own memory matches every slice: it is counted
        # once, and a slice counts the copies of its summaries alone.
        slices = await _promoted_slices(org, str(scope_value), ch=ch)
        counted = [_versions_before(PROMOTED_FROM_USER, {"uid": str(scope_value)}, verified_at)]
        counted += [
            _versions_before(
                f"({_PROMOTED_FROM_SUMMARY} AND NOT {PROMOTED_FROM_USER})", part, verified_at
            )
            for part in slices
            if part["sources"]
        ]
    total = 0
    for where, params in counted:
        row = await ch.query_one(
            f"SELECT count() AS n FROM loom.shared_versions WHERE org = {{org:String}} AND {where}",
            params={"org": org, **params},
        )
        total += int((row or {}).get("n") or 0)
    return total


async def delete_working_memory_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    return await delete_scoped(
        "loom.working_memory", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


_MAP = "loom.entity_canonical_map"
_DECISIONS = "loom.entity_decisions"
_KEYS = "loom.entity_name_keys"


async def delete_entity_canonical_map_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    return await delete_scoped(_MAP, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


async def delete_entity_decisions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every identity decision of the namespace, every version, the one-time pass's rows
    too."""
    return await delete_scoped(
        _DECISIONS, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_entity_records_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every entity record of the namespace, every version. The aliases a record owns are
    `item_links.delete`'s."""
    return await delete_scoped(
        "loom.entity_records", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_entity_pairs_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every entity pair row of the namespace, every version: the suggestions the pass
    wrote and the decisions its admins made on entity addresses."""
    return await delete_scoped(
        "loom.entity_pairs", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_entity_name_keys_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every blocking key row of the namespace."""
    return await delete_scoped(_KEYS, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


# ---------------------------------------------------------------------------
# entity_names.prune: the alias map rows, their blocking keys, their degree rows and the
# one-time pass's entries, of the names only the user's rows held. The alias map holds
# names taken from memory text, so a user erasure removes the names whose only source was
# the user's memories, read from the user's rows while they still exist: the step runs
# before `graph_links.delete` and `memory.retire`. Every other name, and so another
# writer's join, stays. The decision purge prunes the names only the rows it purges
# projected the same way (`prune_names`).
# ---------------------------------------------------------------------------
# A row the user wrote, or a summary of the user's memories wrote, in a table that
# carries the writer and `(namespace, memory_id)`: the graph link tables and loom.memory.
_USER_ROWS = f"({UID} OR {USER_SUMMARY_IDS})"
# A row that holds a name for someone else: not the user's, and not written by a user
# whose erasure will still run (`erasing`, the user among them). Two users erased at once
# would otherwise each count the other's rows, and keep a name only they held for good.
_OTHERS_ROWS = f"NOT (user_id IN {{erasing:Array(String)}} OR {USER_SUMMARY_IDS})"
# Every name the user's rows hold, per namespace: every version, no FINAL.
_USER_NAMES = f"""
    SELECT toString(namespace) AS ns, toString(held) AS name FROM (
        SELECT namespace, entity_a AS held FROM loom.entity_edge_rows
        WHERE org = {{org:String}} AND {_USER_ROWS}
        UNION ALL SELECT namespace, entity_b FROM loom.entity_edge_rows
        WHERE org = {{org:String}} AND {_USER_ROWS}
        UNION ALL SELECT namespace, subject FROM loom.entity_triple_rows
        WHERE org = {{org:String}} AND {_USER_ROWS}
        UNION ALL SELECT namespace, object FROM loom.entity_triple_rows
        WHERE org = {{org:String}} AND {_USER_ROWS}
        UNION ALL SELECT namespace, entity FROM loom.entity_type_rows
        WHERE org = {{org:String}} AND {_USER_ROWS}
        UNION ALL SELECT namespace, arrayJoin(entities) FROM loom.memory
        WHERE org = {{org:String}} AND {_USER_ROWS})
    WHERE held != ''
    GROUP BY ns, name
    """
_CANDIDATES = "{cands:Array(Tuple(String, String))}"


def _held_by_links(others: str) -> str:
    """Of the candidates, those another holder names: a person decision (in force or
    revoked), or a link or type row `others` passes. Each read is bounded by the
    candidates, through the sort key or a projection or skip index on the name column."""
    return f"""
    SELECT toString(namespace) AS ns, toString(name) AS name FROM (
        SELECT namespace, name FROM {_DECISIONS}
        WHERE org = {{org:String}} AND (namespace, name) IN {_CANDIDATES}
          AND kind IN {{kinds:Array(String)}}
        UNION ALL SELECT namespace, entity FROM loom.entity_type_rows
        WHERE org = {{org:String}} AND (namespace, entity) IN {_CANDIDATES} AND {others}
        UNION ALL SELECT namespace, entity_a FROM loom.entity_edge_rows
        WHERE org = {{org:String}} AND (namespace, entity_a) IN {_CANDIDATES} AND {others}
        UNION ALL SELECT namespace, entity_b FROM loom.entity_edge_rows
        WHERE org = {{org:String}} AND (namespace, entity_b) IN {_CANDIDATES} AND {others}
        UNION ALL SELECT namespace, subject FROM loom.entity_triple_rows
        WHERE org = {{org:String}} AND (namespace, subject) IN {_CANDIDATES} AND {others}
        UNION ALL SELECT namespace, object FROM loom.entity_triple_rows
        WHERE org = {{org:String}} AND (namespace, object) IN {_CANDIDATES} AND {others})
    GROUP BY ns, name
    """


def _held_by_memory(others: str) -> str:
    """Last, of the candidates no cheaper holder names, those a memory row `others` passes
    holds, any version, read in the candidates' namespaces. `arrayExists` tests a set,
    where `hasAny` costs time linear in the list for every row and the `entities` bloom
    index prunes nothing at this size."""
    return f"""
    SELECT ns, name FROM (
        SELECT toString(namespace) AS ns, arrayJoin(entities) AS name FROM loom.memory
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND arrayExists(e -> (namespace, e) IN {_CANDIDATES}, entities) AND {others})
    WHERE (ns, name) IN {_CANDIDATES}
    GROUP BY ns, name
    """


_GONE = "{gone:Array(Tuple(String, String))}"
# A mention whose newest row points at a gone name, and that is not gone itself, keeps a
# map row of its own: the delete below takes every row naming a gone name, and the
# mention, which another row holds, is mapped as itself. Its members are found through
# `by_canonical` and confirmed by their own newest row. A rerun finds them mapped already.
_KEEP_MEMBERS = f"""
    INSERT INTO {_MAP} (org, namespace, mention_text, canonical_text, confidence, strategy,
                        evidence_count, created_at, updated_at)
    SELECT org, namespace, mention_text, mention_text AS own, 1, 'self', 1, created_at, now()
    FROM {_MAP} FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND mention_text IN (
          SELECT mention_text FROM {_MAP}
          WHERE org = {{org:String}} AND namespace = {{ns:String}}
            AND canonical_text IN {{names:Array(String)}} AND mention_text != canonical_text)
      AND canonical_text IN {{names:Array(String)}} AND mention_text NOT IN {{names:Array(String)}}
      AND tombstoned_at IS NULL
    """
# The rows naming a gone name, every version: map rows by either side, a gone name's
# blocking keys and degree rows, and the one-time pass's entries by either name (both
# rows of an entry hold both names).
_GONE_MAP_ROWS = f"((namespace, mention_text) IN {_GONE} OR (namespace, canonical_text) IN {_GONE})"
_GONE_KEYS = f"(namespace, name) IN {_GONE}"
_GONE_DEGREE = f"(namespace, entity) IN {_GONE}"
_GONE_ENTRIES = (
    "kind = 'upgrade_separated'"
    f" AND ((namespace, entity) IN {_GONE} OR (namespace, other) IN {_GONE})"
)
_GONE_ROWS = (
    (_MAP, _GONE_MAP_ROWS),
    (_KEYS, _GONE_KEYS),
    ("loom.entity_degree", _GONE_DEGREE),
    (_DECISIONS, _GONE_ENTRIES),
)
# The tables `prune_names` deletes from.
PRUNED_TABLES = tuple(table for table, _ in _GONE_ROWS)


class EntityNamesLeft(RuntimeError):
    """Rows still name a gone name after `prune_names` deleted them: the caller fails
    before the rows that held the names go, so its next run finds the names again."""


async def prune_entity_names_by_user(org: str, user_id: str, *, ch: _CHClient | None = None) -> int:
    """`prune_names` of the names the user's rows hold, where a row of a user whose
    erasure will still run holds no name. Returns the rows deleted."""
    ch = ch or _default_client()
    user: dict[str, Any] = {"org": org, "uid": user_id}
    erasing = sorted({user_id, *await open_user_erasures(org, ch=ch)})
    # Names are compared to every row of the org: the DDL class's deadline, as a delete's.
    with statement_timeout(class_timeout_s("ddl")):
        rows = await ch.query_all(_USER_NAMES, params=user)
    return await prune_names(
        org,
        {(str(r["ns"]), str(r["name"])) for r in rows},
        others=_OTHERS_ROWS,
        params={**user, "erasing": erasing},
        ch=ch,
    )


async def prune_names(
    org: str,
    candidates: set[tuple[str, str]],
    *,
    others: str,
    params: dict[str, Any],
    ch: _CHClient | None = None,
) -> int:
    """The `(namespace, name)` candidates no person decision names and no link, type or
    memory row `others` passes holds (`G`), removed from the alias map, its blocking keys,
    the degree rows and the one-time pass's entries: a mention pointing at one of them is
    mapped as itself first, then every row naming one is deleted, every version, and
    counted again raw. `others` is a predicate over a row of those tables, with `params`;
    it leaves out the rows whose names are judged, which still exist. Bounded by the
    candidates, so a name another row holds, and its joins, stay. Returns the rows deleted;
    EntityNamesLeft while a row still names one."""
    ch = ch or _default_client()
    holders = {**params, "org": org, "kinds": list(PERSON_KINDS)}
    # Names are compared to every row of the org: the DDL class's deadline, as a delete's.
    with statement_timeout(class_timeout_s("ddl")):
        gone = sorted(await _not_held(ch, others, holders, candidates))
    for ns, group in groupby(gone, key=lambda g: g[0]):
        for names in chunks([n for _, n in group]):
            await ch.execute(_KEEP_MEMBERS, params={"org": org, "ns": ns, "names": names})
    deleted = 0
    for part in chunks(gone):
        for table, where in _GONE_ROWS:
            deleted += await delete_scoped(
                table, org=org, scope_where=where, params={"gone": part}, ch=ch
            )
    if left := await _gone_rows_left(ch, org, gone):
        raise EntityNamesLeft(
            f"{left} alias map, blocking key, degree or upgrade entry rows still name an"
            " erased name"
        )
    return deleted


async def _not_held(
    ch: _CHClient, others: str, params: dict[str, Any], candidates: set[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The candidates no other holder names: the cheap holders first, then `loom.memory`
    for the rest, each one statement per chunk of candidates."""
    left = set(candidates)
    for part in chunks(sorted(left)):
        rows = await ch.query_all(_held_by_links(others), params={**params, "cands": part})
        left -= {(str(r["ns"]), str(r["name"])) for r in rows}
    for part in chunks(sorted(left)):
        nss = sorted({ns for ns, _ in part})
        rows = await ch.query_all(
            _held_by_memory(others), params={**params, "cands": part, "nss": nss}
        )
        left -= {(str(r["ns"]), str(r["name"])) for r in rows}
    return left


async def _gone_rows_left(ch: _CHClient, org: str, pairs: list[tuple[str, str]]) -> int:
    """The map, key, degree and entry rows still naming a gone name, counted raw after
    the deletes."""
    left = 0
    with statement_timeout(class_timeout_s("ddl")):
        for part in chunks(pairs):
            for table, where in _GONE_ROWS:
                row = await ch.query_one(
                    f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} AND {where}",
                    params={"org": org, "gone": part},
                )
                left += int((row or {}).get("n") or 0)
    return left


async def delete_chunks_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every chunk of the scope, a retired one too."""
    return await delete_scoped(
        "loom.chunks", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_chunks_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every version of the chunks of every document the user wrote, in any namespace of
    the org."""
    return await delete_scoped(
        "loom.chunks", org=org, scope_where=UID, params={"uid": user_id}, ch=ch
    )


async def delete_chunk_ivf_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every vector copy row of the scope's chunks, of any version and model."""
    return await delete_scoped(
        "loom.chunk_ivf", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


def erasable(rows: CopyRows) -> CopyRows:
    """Those of `rows` the step's legal-hold filter lets it erase, the filter
    `delete_chunk_ivf` gets from `count_then_mutate`: one value, so the rows a re-centre
    leaves out of its means are the rows `delete_chunk_ivf` deletes."""
    held_sql, held_params = doc_filter_sql("loom.chunk_ivf")
    return CopyRows(f"{rows.where}{held_sql}", {**rows.params, **held_params})


# The copy rows written before a completed saga's census, for its re-verify.
_CHUNK_IVF_BEFORE: Final = " AND created_at < {before:DateTime}"


def chunk_ivf_of_user(user_id: str, *, before: datetime | None = None) -> CopyRows:
    """The copy rows of the chunks the user wrote (written before `before` alone, when
    given)."""
    return _before(CopyRows(UID, {"uid": user_id}), before)


def chunk_ivf_of_namespaces(
    namespaces: Sequence[str], *, before: datetime | None = None
) -> CopyRows:
    """The copy rows of the namespaces' chunks (written before `before` alone, when
    given)."""
    return _before(
        CopyRows("namespace IN {erased_ns:Array(String)}", {"erased_ns": list(namespaces)}),
        before,
    )


def _before(scope: CopyRows, before: datetime | None) -> CopyRows:
    if before is None:
        return scope
    return CopyRows(scope.where + _CHUNK_IVF_BEFORE, {**scope.params, "before": before})


async def delete_chunk_ivf(
    org: str, namespace: str, model: str, scope: CopyRows, *, ch: _CHClient | None = None
) -> int:
    """The copy rows of `scope` in one namespace, of one model, under the step's
    legal-hold filter: the clusters lease that orders their re-centre is the
    namespace's."""
    return await delete_scoped(
        "loom.chunk_ivf",
        org=org,
        scope_where=f"{NS_EQ} AND embedding_model = {{model:String}} AND {scope.where}",
        params={"ns": namespace, "model": model, **scope.params},
        ch=ch,
    )


async def with_documents_of(
    org: str, user_id: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """Which of `namespaces` hold a document version the user wrote: those where the
    user's chunk rows were, which the chunk step deleted before the copy step reads this.
    The documents step deletes the versions after both."""
    if not namespaces:
        return []
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT namespace FROM loom.documents WHERE {ORG_UID} "
            "AND namespace IN {ns:Array(String)} ORDER BY namespace",
            params={"org": org, "uid": user_id, "ns": list(namespaces)},
        )
    return [str(r["namespace"]) for r in rows]


async def delete_vector_centroids_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Every centroid of the scope's clustered vector copies, of every class, scope and
    generation, and the clusters of each derived shadow it names, which the shadow's
    target holds (`CENTROIDS_NS_EQ`)."""
    return await delete_scoped(
        "loom.vector_centroids",
        org=org,
        scope_where=CENTROIDS_NS_EQ,
        params={"ns": namespace},
        ch=ch,
    )


async def delete_document_centroids(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every generation of the document centroids of `namespaces`, of every scope: the
    clusters an earlier build's copy back-fill trained that a user erasure reaches and no
    read serves (`vector_copy_state.trained_namespaces`), means of a sample that may hold
    an erased chunk's vector."""
    return await delete_scoped(
        "loom.vector_centroids",
        org=org,
        scope_where=f"{NS_EQ} AND vector_class = {{cls:String}}",
        params={"ns": list(namespaces), "cls": "documents"},
        ch=ch,
    )


# The coded copies of memory's `ivf` scopes.
MEMORY_COPY_TABLES: Final = ("loom.memory_ivf", "loom.memory_chunk_ivf")


async def delete_memory_copies(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Every row of the scope's memory copies, and every generation of its memory
    centroids: the copies hold vectors of `loom.memory_embeddings` and
    `loom.memory_chunks`, which the `ivf` build copies again from the rows the erasure
    leaves, and a centroid is a mean of a sample that may hold an erased vector."""
    names = {"ns": namespace if isinstance(namespace, str) else list(namespace)}
    deleted = 0
    for table in MEMORY_COPY_TABLES:
        deleted += await delete_scoped(table, org=org, scope_where=NS_EQ, params=names, ch=ch)
    return deleted + await delete_scoped(
        "loom.vector_centroids",
        org=org,
        scope_where=f"{NS_EQ} AND vector_class = {{cls:String}}",
        params={**names, "cls": "memory"},
        ch=ch,
    )


# The postings worker records the start of each fill statement on the `terms` row before
# it sends it; the copy back-fill records the start of each batch and of each training on
# the `copy/documents` row before it reads chunk rows, and the fill of a derived shadow's
# copy that of each statement on its target's row of it (`shadow_copy`), which stops
# inside the fill limit. An erasure waits each out (`index_state.slot_fill_wait_seconds`).
TERMS_FILL = index_state.slot_fill_wait(DOCUMENT_INDEX, TERMS, FENCE_SECONDS)
COPY_FILL = index_state.slot_fill_wait(DOCUMENT_INDEX, methods.COPY_SLOT, COPY_FILL_LIMIT_SECONDS)
SHADOW_COPY_FILL = index_state.slot_fill_wait(DOCUMENT_INDEX, methods.SHADOW_COPY_SLOT)


async def _term_rows_left(where: str, params: dict[str, Any], *, ch: _CHClient) -> int:
    """The term rows `where` names that are still stored, counted after their delete. A
    wait that never saw its mutation, or saw it removed, returns as it does for one that
    ran. A term row carries no writer: with its chunk row gone, no run of the step and no
    census of the writer reaches it. So the chunk rows are deleted only once this is 0,
    and until then the census counts them. The delete that follows names both kinds of
    row: a chunk written after this count has its term rows in no earlier delete, and a
    delete of chunk rows alone would leave them."""
    # The sort key orders a namespace's rows by term, so the count reads every term range
    # of the namespace: it takes the DDL class's deadline, as the delete it reads back
    # does, where the read deadline would fail the step on a large namespace. With
    # `ch_timeout_ddl_s` 0 the scope sets nothing and the read deadline stands.
    with statement_timeout(class_timeout_s("ddl")):
        row = await ch.query_one(
            f"SELECT count() AS term_rows FROM loom.chunk_terms WHERE {where}", params=params
        )
    left = int((row or {}).get("term_rows") or 0)
    if left:
        log.warning(
            "erasure: %d term rows of loom.chunk_terms are stored after their delete; "
            "their chunk rows stay for the census and the next run",
            left,
        )
    return left


async def delete_chunk_terms_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the namespace's postings: the term rows, then every row left once no term
    row of the namespace is stored (`_term_rows_left`). It reads no row of loom.chunks,
    so it runs after their delete and any number of times. Returns the rows deleted."""
    rows, _every = await delete_namespace_chunk_terms(org, namespace, ch=ch)
    return rows


async def delete_namespace_chunk_terms(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> tuple[int, bool]:
    """`delete_chunk_terms_by_namespace`, answering the rows deleted and whether the
    second delete ran: False when term rows were stored after the first, so the chunk
    rows stay."""
    ch = ch or _default_client()
    term_rows = await delete_scoped(
        "loom.chunk_terms",
        org=org,
        scope_where=f"{NS_EQ} AND {TERM_ROWS}",
        params={"ns": namespace},
        ch=ch,
    )
    held, held_params = doc_filter_sql("loom.chunk_terms")
    left = await _term_rows_left(
        f"org = {{org:String}} AND {NS_IN} AND {TERM_ROWS}{held}",
        {"org": org, "ns": namespaces_of(namespace), **held_params},
        ch=ch,
    )
    if left:
        return max(0, term_rows - left), False
    every = await delete_scoped(
        "loom.chunk_terms",
        org=org,
        scope_where=NS_EQ,
        params={"ns": namespace},
        ch=ch,
    )
    return term_rows + every, True


def _user_chunk_rows(kept: str = "") -> str:
    """A user's chunk rows after the key bound as `after_*`, in key order, less those
    `kept` (a legal-hold filter's fragment) leaves out: a chunk row alone carries the
    writer, and names the chunk whose term rows leave with it."""
    return (
        "SELECT namespace, version_id, chunk_idx FROM loom.chunk_terms"
        f" WHERE {ORG_UID} AND {CHUNK_ROWS} AND (namespace, version_id, chunk_idx)"
        f" > ({{after_ns:String}}, {{after_id:UInt64}}, {{after_idx:UInt32}}){kept}"
        " ORDER BY namespace, version_id, chunk_idx LIMIT {page:UInt32}"
    )


_CHUNKS_IN = "(version_id, chunk_idx) IN {pairs:Array(Tuple(UInt64, UInt32))}"
# The most chunks one delete names; `ch_params.chunks` cuts a list to what one bound
# parameter carries, which is fewer.
_CHUNK_TERMS_PAGE = 10_000  # not a setting: bounds one read and one statement


async def delete_chunk_terms_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the postings of every chunk the user wrote, in any namespace of the org.
    The chunk rows name them: read a page at a time in key order, then deleted per
    namespace by the chunks' ids, the term rows first and every row left of those chunks
    once no term row of them is stored (`_term_rows_left`). It reads no row of
    loom.chunks, so it runs after their delete and any number of times; a run that stopped
    between the two deletes, or whose term rows stayed, finds the chunk rows again.
    Returns the chunks whose postings were deleted."""
    ch = ch or _default_client()
    # A held document's versions are never read, so none of their rows is deleted.
    kept, kept_params = doc_filter_sql("loom.chunk_terms")
    after: tuple[Any, Any, Any] = ("", 0, 0)
    total = 0
    while True:
        page = await ch.query_all(
            _user_chunk_rows(kept),
            params={
                "org": org,
                "uid": user_id,
                "after_ns": after[0],
                "after_id": after[1],
                "after_idx": after[2],
                "page": _CHUNK_TERMS_PAGE,
                **kept_params,
            },
        )
        for namespace, held in groupby(page, key=lambda r: r["namespace"]):
            for pairs in chunks([(r["version_id"], r["chunk_idx"]) for r in held]):
                params = {"org": org, "ns": namespace, "pairs": pairs, **kept_params}
                term_rows = f"{ORG_NS} AND {TERM_ROWS} AND {_CHUNKS_IN}{kept}"
                await run_lightweight_delete(
                    "loom.chunk_terms", where=term_rows, params=params, ch=ch
                )
                if await _term_rows_left(term_rows, params, ch=ch):
                    continue
                await run_lightweight_delete(
                    "loom.chunk_terms",
                    where=f"{ORG_NS} AND {_CHUNKS_IN}{kept}",
                    params=params,
                    ch=ch,
                )
                total += len(pairs)
        if len(page) < _CHUNK_TERMS_PAGE:
            return total
        last = page[-1]
        after = (last["namespace"], last["version_id"], last["chunk_idx"])


async def delete_derived_facts_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete per-occurrence derived facts for a namespace. derived_facts
    is plain MergeTree with no soft-delete column, so erasure is an ALTER
    DELETE, not a tombstone."""
    return await count_then_mutate(
        "loom.derived_facts",
        count_where="org = {org:String} AND namespace = {ns:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


async def delete_memory_reinforcement_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete the namespace's folded reinforcement rows.
    ReplacingMergeTree keyed on identity + memory_key with no soft-delete
    column, so erasure is an ALTER DELETE."""
    return await count_then_mutate(
        "loom.memory_reinforcement",
        count_where="org = {org:String} AND namespace = {ns:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


async def delete_memory_folds_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete the namespace's folded rows, one per memory. ReplacingMergeTree keyed on
    identity, memory_key and memory_id with no soft-delete column, so erasure is an ALTER
    DELETE."""
    return await count_then_mutate(
        "loom.memory_folds",
        count_where="org = {org:String} AND namespace = {ns:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


async def delete_procedure_runs_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's procedure run ledger (loom.procedure_runs:
    agent, session_id, visited node ids and the agent's free-text note per
    run). Plain MergeTree, no soft-delete column → ALTER DELETE."""
    return await count_then_mutate(
        "loom.procedure_runs",
        count_where="org = {org:String} AND namespace = {ns:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


async def delete_query_nodes_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's query nodes (loom.query_nodes: the text of
    every question asked, its embedding and what it returned).
    AggregatingMergeTree, no soft-delete column → ALTER DELETE."""
    return await count_then_mutate(
        "loom.query_nodes",
        count_where="org = {org:String} AND namespace = {ns:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


SESSION_OUTCOME_TABLES = ("loom.session_outcomes_by_user",)


async def delete_session_outcomes_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's session outcome labels (a judge's one-line
    reading of each session). RMT with no soft-delete column → ALTER DELETE."""
    (table,) = SESSION_OUTCOME_TABLES
    return await count_then_mutate(
        table,
        count_where="org = {org:String} AND namespace = {ns:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND namespace = {ns:String}",
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


async def delete_session_outcomes_by_user(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> int:
    """Hard-delete one user's session outcome labels (the judge's reason
    reads their session). A row carrying user '-' leaves with its namespace."""
    return await delete_scoped(
        SESSION_OUTCOME_TABLES[0], org=org, scope_where=UID, params={"uid": user_id}, ch=ch
    )


# Derived-text aggregates: every distinct term of every memory excerpt and
# knowledge chunk in a namespace, plus per-row lengths, and the spelling counts of
# memory excerpts. The words ARE the content, so they sit inside the erasure
# boundary. session_term_freq holds only term hashes and counts of session turns,
# and leaves with its namespace too. Plain AggregatingMergeTree /
# ReplacingMergeTree with no soft-delete column → ALTER DELETE. No user_id on any
# of them: a namespace erasure deletes them, and a user erasure rebuilds the
# spelling counts (`rebuild_spellings_by_user`), which a search trace shows.
TERM_AGGREGATE_TABLES: tuple[str, ...] = (
    "loom.memory_term_freq",
    "loom.memory_doc_stats",
    "loom.chunk_term_freq",
    "loom.session_term_freq",
    spelling_rollup_sql.TABLE,
)
# The term statistics of content namespaces on the cell: term hashes and counts of the
# text on their content shards. Only the Postgres authority writes them. The step deletes
# what the refresh has copied. The refresh can copy the counts again while the shards
# still hold them, so the content drop step must delete them too once it drops the old
# `ns_id`; no step runs it yet (`census.CONTENT_DROP`,
# docs/architecture/content-shards.md#term-statistics).
CONTENT_TERM_STATS_TABLE = "loom.content_term_stats"


class SpellingClaimBusy(StepClaimBusy):
    """A namespace's spelling rebuild claim stayed taken past the step's wait."""

    def __init__(self, namespace: str, *, holder: str | None, saga: str) -> None:
        super().__init__(
            f"namespace {namespace}: another rebuild of its spelling counts holds its claim; "
            "recovery retries",
            holder=holder,
            saga=saga,
        )


async def _wait_out_rebuilds(ch: _CHClient, org: str, namespaces: list[str]) -> None:
    """Return once no rebuild holds the spelling claim of any of the namespaces
    (`spelling_rollup_sql.rebuild_claim`): one that read their rows before the erasure
    deleted them has landed its fold, and one that starts after finds none of them.
    SpellingClaimBusy when one still holds it after the wait."""
    claims = {spelling_rollup_sql.rebuild_claim(org, ns): ns for ns in namespaces}
    deadline = time.monotonic() + spelling_rollup_sql.CLAIM_WAIT_S
    while True:
        name = await leases.any_live(list(claims), ch=ch)
        if name is None:
            return
        if time.monotonic() > deadline:
            # the holder, which the saga judges the failure by; one let go meanwhile is
            # read again
            held = await leases.holder_row(name, ch=ch)
            if held is not None and not held.stale:
                namespace, saga = claims[name], current_saga()[0]
                raise SpellingClaimBusy(namespace, holder=held.holder, saga=saga)
        await asyncio.sleep(1.0)


async def delete_term_aggregates_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's rows from every term-frequency / doc-stats aggregate and
    the spelling counts, once no refresh pass or rebuild of the spelling counts that may
    have read the namespace's search rows before their delete is still running. Returns the
    total rows deleted across the tables."""
    ch = ch or _default_client()
    namespaces = [namespace] if isinstance(namespace, str) else list(namespace)
    # a pass started since the search rows' delete reads none of them
    await _wait_refresh(ch, spelling_rollup_sql.VIEW)
    await _wait_out_rebuilds(ch, org, namespaces)
    total = 0
    for table in TERM_AGGREGATE_TABLES:
        total += await count_then_mutate(
            table,
            count_where="org = {org:String} AND namespace = {ns:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": namespace},
            final=False,
            ch=ch,
        )
    if pg.enabled():
        total += await count_then_mutate(
            CONTENT_TERM_STATS_TABLE,
            count_where="org = {org:String} AND namespace = {ns:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": namespace},
            final=False,
            ch=ch,
        )
    return total


# Every namespace that holds a row of the user, deleted ones included, or a shared copy
# promoted from one. A summary or a copy built from the user's memories is a search row
# of another identity in the namespace of those memories; once the user's rows are
# deleted, a copy promoted since may be all that names that namespace. A copy of a
# summary needs no read of its own: the census finds one through the user's rows, which
# name its namespace.
_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory WHERE {ORG_UID} "
    f"UNION DISTINCT SELECT DISTINCT namespace FROM loom.memory_embeddings WHERE {ORG_UID} "
    "UNION DISTINCT SELECT DISTINCT namespace FROM loom.shared "
    f"WHERE org = {{org:String}} AND {PROMOTED_FROM_USER}"
)


async def user_namespaces(org: str, user_id: str, *, ch: _CHClient) -> set[str]:
    """Each namespace that holds a row of the user or a copy of one (`_USER_NAMESPACES`)."""
    # A row the census counted may have been written on another replica.
    with sequential_reads():
        rows = await ch.query_all(_USER_NAMESPACES, params={"org": org, "uid": user_id})
    return {str(r["namespace"]) for r in rows}


async def rebuild_spellings_by_user(
    org: str,
    user_id: str,
    *,
    deleted_from: Collection[str],
    ch: _CHClient | None = None,
) -> int:
    """Rebuild the spelling counts from the live rows of every namespace that holds a row of
    the user or a copy of one, and of `deleted_from`, those that held one before the caller
    deleted them, so no spelling only the user wrote stays counted. Runs after the steps
    that delete the user's search rows and those built from them, once a refresh pass
    that was running when they were deleted has committed: a pass that starts later reads
    none of them. The delete and the fold, one range of a namespace's keys a statement, run
    under each namespace's claim, which every rebuild holds, so no other rebuild's fold that
    read the user's rows lands after the delete. Returns the roll-up rows deleted;
    SpellingClaimBusy when a claim stays taken past the wait."""
    ch = ch or _default_client()
    namespaces = sorted(await user_namespaces(org, user_id, ch=ch) | set(deleted_from))
    if not namespaces:
        return 0
    await _wait_refresh(ch, spelling_rollup_sql.VIEW)
    params = {"org": org, "ns": namespaces}
    saga, _ = current_saga()
    claims = {spelling_rollup_sql.rebuild_claim(org, ns): ns for ns in namespaces}
    try:
        async with leases.cluster_leases(
            list(claims),
            ttl_s=spelling_rollup_sql.CLAIM_TTL_S,
            wait_s=spelling_rollup_sql.CLAIM_WAIT_S,
            holder=step_holder(saga, leases.default_holder()),
            ch=ch,
        ):
            deleted = await count_then_mutate(
                spelling_rollup_sql.TABLE,
                count_where=ORG_NS,
                mutation="DELETE",
                mutation_where=ORG_NS,
                params=params,
                final=False,
                ch=ch,
            )
            sample = await ch.query_all(
                spelling_rollup_sql.SAMPLE_SQL,
                params={**params, "every": spelling_rollup_sql.SAMPLE_EVERY},
            )
            for sql, fold in spelling_rollup_sql.fold_slices(org, namespaces, sample):
                with statement_timeout(spelling_rollup_sql.FOLD_TIMEOUT_S):
                    await ch.execute(sql, params=fold)
    except leases.LeaseBusy as e:
        raise SpellingClaimBusy(claims[e.name], holder=e.holder, saga=saga) from e
    return deleted


# Raw transcripts outlive their memories unless erased explicitly: every
# memory.set_from_messages call persists the caller's messages verbatim in
# loom.memory_evidence (one row per message, with user_id), and a deferred
# call parks the whole request JSON in loom.memory_extraction_queue until the
# extraction_queue worker replays it. Neither table carries tombstoned_at;
# both are ReplacingMergeTree → ALTER DELETE.
_RAW_EVIDENCE_TABLES = (
    "loom.memory_evidence",
    "loom.memory_extraction_queue",
    "loom.memory_user_corrections",
)


async def delete_raw_evidence_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a user's raw transcripts (evidence rows, queued extraction requests and
    the user corrections read from them) across namespaces. Returns rows deleted."""
    total = 0
    for table in _RAW_EVIDENCE_TABLES:
        total += await count_then_mutate(
            table,
            count_where="org = {org:String} AND user_id = {uid:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND user_id = {uid:String}",
            params={"org": org, "uid": user_id},
            ch=ch,
        )
    return total


async def delete_raw_evidence_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's raw transcripts (evidence rows, queued extraction requests
    and the user corrections read from them). Returns rows deleted."""
    total = 0
    for table in _RAW_EVIDENCE_TABLES:
        total += await count_then_mutate(
            table,
            count_where="org = {org:String} AND namespace = {ns:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": namespace},
            ch=ch,
        )
    return total


async def delete_raw_evidence_by_session(
    org: str,
    namespace: str,
    session_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete one session's raw transcript (evidence rows, queued extraction requests
    and the user corrections read from them), the evidence rows stored in the namespace's
    derived shadow too. Returns rows deleted."""
    total = 0
    for table in _RAW_EVIDENCE_TABLES:
        where = f"org = {{org:String}} AND {table_session_pred(table)}"
        total += await count_then_mutate(
            table,
            count_where=where,
            mutation="DELETE",
            mutation_where=where,
            params={"org": org, "ns": namespace, "sid": session_id},
            ch=ch,
        )
    return total


async def _delete_capture_inbox(
    org: str, scope_where: str, params: dict[str, Any], ch: _CHClient | None
) -> int:
    """Delete the captures in scope whose landing the erasure refuses (KeeperMap key drops;
    none under the Postgres authority, which writes no entry); returns the entries counted
    before the delete."""
    if pg.enabled():
        return 0
    if isinstance(params.get("ns"), (list, tuple)):
        scope_where = ns_list_predicate(scope_where)
        params = {**params, "ns": [str(x) for x in params["ns"]]}
    where = f"org = {{org:String}} AND {scope_where} AND accepted_at < {{by:DateTime64(3)}}"
    bound = {"org": org, **params, "by": recorded_at() + timedelta(seconds=CAPTURE_SKEW_S)}
    ch = ch or _default_client()
    row = await ch.query_one(f"SELECT count() AS n FROM loom.capture_inbox WHERE {where}", bound)
    n = int(row["n"]) if row else 0
    if n:
        await run_keeper_delete("loom.capture_inbox", where=where, params=bound, ch=ch)
    return n


async def delete_capture_inbox_by_user(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> int:
    """Delete the user's capture inbox entries the erasure refuses, in every namespace:
    those accepted before it was requested or within `CAPTURE_SKEW_S` after."""
    return await _delete_capture_inbox(org, "user_id = {uid:String}", {"uid": user_id}, ch)


async def delete_capture_inbox_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Delete a namespace's capture inbox entries the erasure refuses: those accepted
    before it was requested or within `CAPTURE_SKEW_S` after."""
    return await _delete_capture_inbox(org, "namespace = {ns:String}", {"ns": namespace}, ch)


# Link and kind suggestions: jobs and rejections go by predicate, suggestions by fingerprint
# (`_delete_suggestion_versions`).
async def delete_link_suggestions_by_user(
    org: str, user_id: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Hard-delete the jobs of the user's captures, the suggestions naming a row of the user
    at either end or that the user decided or captured, and the rejections naming a row of
    the user. Returns rows deleted."""
    return await _delete_link_suggestions(
        org,
        {"uid": user_id, "spellings": list(spellings)},
        jobs=JOB_PERSON,
        suggestions=SUGGESTION_ERASED,
        rejections=SUGGESTION_PERSON,
        ch=ch,
    )


async def delete_link_suggestions_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Hard-delete a namespace's suggestion jobs, suggestions and rejections. `namespace` is
    in each sort key, so the predicate reaches every version. Returns rows deleted."""
    total = 0
    for table in (JOBS_TABLE, SUGGESTIONS_TABLE, REJECTIONS_TABLE):
        total += await delete_scoped(
            table, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
        )
    return total


async def delete_link_suggestions_by_session(
    org: str, namespace: str, session_id: str, *, ch: _CHClient | None = None
) -> int:
    """Hard-delete one session's suggestion jobs and rejections, and every version of each
    suggestion one of whose versions names the session. Returns rows deleted."""
    return await _delete_link_suggestions(
        org,
        {"ns": namespace, "sid": session_id},
        jobs=table_session_pred(JOBS_TABLE),
        suggestions=table_session_pred(SUGGESTIONS_TABLE),
        rejections=table_session_pred(REJECTIONS_TABLE),
        ch=ch,
    )


async def _delete_link_suggestions(
    org: str,
    params: dict[str, Any],
    *,
    jobs: str,
    suggestions: str,
    rejections: str,
    ch: _CHClient | None,
) -> int:
    """The jobs and rejections each predicate matches, and every version of each suggestion
    one of whose versions `suggestions` matches."""
    n = await delete_scoped(JOBS_TABLE, org=org, scope_where=jobs, params=params, ch=ch)
    n += await _delete_suggestion_versions(org, suggestions, params, ch=ch)
    return n + await delete_scoped(
        REJECTIONS_TABLE, org=org, scope_where=rejections, params=params, ch=ch
    )


async def _delete_suggestion_versions(
    org: str, match: str, params: dict[str, Any], *, ch: _CHClient | None
) -> int:
    """Every version of each suggestion that has a version matching `match`. A version names
    only the people and session of its own write: `decided_by` is set on the decided version
    alone, a refresh keeps only the newest owners, and a refresh may bind ends of another
    user or session. Deleting only the matching versions would let FINAL serve an older
    pending version again, its reason and quote included; and a FINAL count sees 0 when
    only an older version matches, while the census counts every version. So the
    suggestions are read first, without FINAL, and deleted by fingerprint, as
    `delete_corrections_by_user` deletes by id."""
    client = ch or _default_client()
    with sequential_reads():
        found = await client.query_all(
            f"SELECT DISTINCT namespace, fingerprint FROM {SUGGESTIONS_TABLE}"
            f" WHERE org = {{org:String}} AND {match}",
            params={**params, "org": org},
        )
        # Sorted: the mutation's tag hashes the values bound, so a rerun over the same
        # suggestions matches its own pending mutation. A FixedString is read as bytes,
        # whose str() would bind its repr.
        pairs = sorted((str(r["namespace"]), hash_text(r["fingerprint"])) for r in found)
        n = 0
        for chunk in chunks(pairs):
            # The pairs are bound: a mutation takes no subquery.
            n += await delete_scoped(
                SUGGESTIONS_TABLE,
                org=org,
                scope_where=SUGGESTION_FPS,
                params={"pairs": chunk},
                ch=ch,
            )
    return n


# Change requests: a row is the asks of one session or run, or of a principal whose asks
# name neither or come past the bound on asks, or one decision on them. Each version of a
# row names the same memory and carries the session it came from in `asked_session`, so
# the rows go by predicate; an older version of a principal's row from another session,
# outside the scope, can be read again once the newest is deleted.
async def delete_change_requests_by_user(
    org: str, user_id: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Hard-delete the requests on the user's memories, those the user made and those whose
    asker's label holds the user's person entry, whose text may hold what a bot read for
    them, then write `<erased>` for the user where they decided a request on another's
    memory: the decision stays, so what they rejected is not filed again. Returns rows
    reached."""
    params = {"uid": user_id, "spellings": list(spellings)}
    n = await delete_scoped(
        CHANGE_REQUESTS_TABLE, org=org, scope_where=CHANGE_REQUEST_PERSON, params=params, ch=ch
    )
    where = f"org = {{org:String}} AND {CHANGE_REQUEST_DECIDED}"
    return n + await count_then_mutate(
        CHANGE_REQUESTS_TABLE,
        count_where=where,
        mutation=f"UPDATE decided_by = {_erased('decided_by')}",
        mutation_where=where,
        params={"org": org, **params},
        final=False,
        ch=ch,
    )


async def delete_change_requests_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Hard-delete a namespace's change requests and decisions. Returns rows deleted."""
    return await delete_scoped(
        CHANGE_REQUESTS_TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_change_requests_by_session(
    org: str, namespace: str, session_id: str, *, ch: _CHClient | None = None
) -> int:
    """Hard-delete the requests on one session's memories and those the session made.
    Returns rows deleted."""
    return await delete_scoped(
        CHANGE_REQUESTS_TABLE,
        org=org,
        scope_where=table_session_pred(CHANGE_REQUESTS_TABLE),
        params={"ns": namespace, "sid": session_id},
        ch=ch,
    )


async def delete_memory_chunks_by_user(
    org: str,
    user_id: str,
    *,
    tombstoned_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete the verbatim chunks of a user: the chunks stamped with the
    user, and the no-user chunks (`NO_CHUNK_USER`) whose parent (namespace, key) pairs
    are the user's, read from loom.memory (tombstoned rows included — the memory
    step runs first and the chunks must follow it, not escape it). Another
    user's chunks of a shared key stay (`CHUNK_KEYS_IN`), matched under their names'
    targets (`under_targets`). The chunks of a summary of the user's memories go too, by
    the summary's agent, user and key. One delete for each entry of `_user_chunk_scopes`,
    in its order."""
    ch = ch or _default_client()
    total = 0
    for scope_where, params in await _user_chunk_scopes(org, user_id, ch=ch):
        total += await delete_scoped(
            "loom.memory_chunks",
            org=org,
            scope_where=scope_where,
            params=params,
            tombstoned_by=tombstoned_by,
            ch=ch,
        )
    return total


async def _user_chunk_scopes(
    org: str, user_id: str, *, ch: _CHClient
) -> list[tuple[str, dict[str, Any]]]:
    """The predicate and the bound values of each statement on the user's chunks, in
    order: `CHUNK_KEYS_IN` for each slice of the user's (namespace, key) pairs under their
    names' targets (one empty slice when there are none), then `SUMMARY_CHUNKS_IN` for
    each slice of the identities of the summaries of the user's memories."""
    pairs = under_targets(await user_key_pairs(org, user_id, ch=ch))
    scopes: list[tuple[str, dict[str, Any]]] = [
        (CHUNK_KEYS_IN, {"uid": user_id, "target_keys": part})
        for part in slices_or_one_empty(pairs)
    ]
    identities = (await user_summary_rows(org, user_id, ch=ch)).identities
    # a no-user chunk of the summary too, as for the user's own keys
    legacy = {
        (ns, agent, no_user, key) for ns, agent, _, key in identities for no_user in NO_CHUNK_USER
    }
    scopes += [
        (SUMMARY_CHUNKS_IN, {"rows": rows}) for rows in chunks(sorted(set(identities) | legacy))
    ]
    return scopes


async def tombstone_memory_chunks_by_user(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> int:
    """Stamp `tombstoned_at` on the chunks `delete_memory_chunks_by_user` deletes: one
    stamp for each entry of `_user_chunk_scopes`, in its order. Returns the rows
    counted."""
    ch = ch or _default_client()
    total = 0
    for scope_where, params in await _user_chunk_scopes(org, user_id, ch=ch):
        total += await tombstone_scoped(
            "loom.memory_chunks",
            org=org,
            scope_where=scope_where,
            params=params,
            ch=ch,
            final=False,
        )
    return total


async def delete_memory_chunks_by_session(
    org: str, namespace: str, session_id: str, *, ch: _CHClient | None = None
) -> int:
    """Delete the raw-turn chunks a capture stored in the namespace's derived shadow beside
    its evidence rows (`table_session_pred`), which a person erasure binds them to: before
    those rows, so none outlives them. Then the shadow's memory chunk index, which holds
    copies of their vectors, is asked to be built again without them. Returns rows
    deleted."""
    deleted = await delete_scoped(
        "loom.memory_chunks",
        org=org,
        scope_where=table_session_pred("loom.memory_chunks"),
        params={"ns": namespace, "sid": session_id},
        ch=ch,
    )
    if deleted:
        await index_state.request_purge(
            MEMORY_CHUNK_INDEX, org, shadow_of(namespace), actor=ERASURE_ACTOR, ch=ch
        )
    return deleted


async def delete_memory_chunks_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete every verbatim memory chunk in a namespace."""
    return await delete_scoped(
        "loom.memory_chunks", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


# The memory tables whose rows name the principals of acts on a memory: the rows and their
# history.
PRINCIPAL_TABLES = ("loom.memory", "loom.memory_versions")


def _erased(column: str) -> str:
    """`<erased>` in place of the principal `column` names, of the kind it named: a service
    account's act stays `process:`, so the trust the row reads with does not change."""
    return (
        f"if(startsWith({column}, '{PROCESS_PREFIX}'), "
        f"'{PROCESS_PREFIX}{ERASED}', '{HUMAN_PREFIX}{ERASED}')"
    )


def _acts_named(before: bool) -> str:
    """A memory version whose check or lock names the user (`MEMORY_ACTS`)."""
    return "(" + " OR ".join(memory_act(c, before=before) for c in MEMORY_ACTS) + ")"


def _acts_scrub(before: bool) -> str:
    """Each act that names the user rewritten, the other kept. The act stays, with its time,
    its mode and the hash a check covers, as a decision's review records stay after
    `decision_reviews.scrub` and project `<erased>` there."""
    return "UPDATE " + ", ".join(
        f"{c} = if({memory_act(c, before=before)}, {_erased(c)}, {c})" for c in MEMORY_ACTS
    )


# The principals a memory's versions name that `memory_names` finds by memory: the
# condition naming the user on a version and its rewrite.
_BY_MEMORY = {
    WRITER: (names_user(WRITER), f"{WRITER} = {_erased(WRITER)}"),
    RESOLVER: (RESOLVED_BY_USER, f"{RESOLVER} = {RESOLVER_SCRUB}"),
}


def _by_memory(
    named: memory_names.Named, params: dict[str, Any]
) -> Iterator[tuple[str, str, str, dict[str, Any]]]:
    """For the writer and the resolver, per statement's share of the memories `named` takes
    (`one_of_by_statement`: a mutation takes no subquery, and its parameters ride its
    URL), the principal, the condition naming the user on those memories' versions, its
    rewrite and the parameters."""
    for column, memories in ((WRITER, named.writes), (RESOLVER, named.resolves)):
        names, rewrite = _BY_MEMORY[column]
        extra = _resolver_params(params["spellings"]) if column == RESOLVER else {}
        for term, bound in one_of_by_statement(
            "(namespace, memory_id)", memories, "memories", of="Tuple(String, UUID)"
        ):
            where = f"org = {{org:String}} AND {names} AND {term}"
            yield column, where, rewrite, {**params, **extra, **bound}


def _resolver_params(spellings: Sequence[str]) -> dict[str, str]:
    return {"resolver": resolver_pattern(spellings), "resolver_erased": RESOLVER_ERASED}


def _principal_params(
    org: str, spellings: Sequence[str], before: datetime | None
) -> dict[str, Any]:
    """The parameters of the conditions above for the user (`spellings`, lower-cased), with
    `before` as their time bound. The spellings are sorted, as the label scrub's: a rerun's
    mutation tag then matches its own pending mutation."""
    params: dict[str, Any] = {"org": org, "spellings": sorted(set(spellings))}
    if before is not None:
        params["cut"] = before
    return params


async def scrub_principals_by_user(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """`<erased>` in place of the user wherever a memory of any writer, in any namespace of
    the org, names them (`spellings`, lower-cased) as the principal of an act on it, on
    every version of its rows and history (`MEMORY_PRINCIPALS`): as its verifier, as the
    holder of its lock and as who settled a conflict over it, and as its writer unless the
    memory is their own (`memory_names`); with `before`, only an act made before that
    time. The versions each statement rewrote, summed: one naming the user in an act, as
    its writer and in a marker counts once for each of the three."""
    if not spellings:
        return 0
    ch = ch or _default_client()
    bounded = before is not None
    params = _principal_params(org, spellings, before)
    acts = f"org = {{org:String}} AND {_acts_named(bounded)}"
    total = 0
    for table in PRINCIPAL_TABLES:
        total += await count_then_mutate(
            table,
            count_where=acts,
            mutation=_acts_scrub(bounded),
            mutation_where=acts,
            params=params,
            final=False,  # every version, so no read of the history names the user
            ch=ch,
        )
    named = await memory_names.named_memories(org, spellings, before=before, ch=ch)
    for _, where, rewrite, bound in _by_memory(named, params):
        for table in PRINCIPAL_TABLES:
            total += await count_then_mutate(
                table,
                count_where=where,
                mutation="UPDATE " + rewrite,
                mutation_where=where,
                params=bound,
                final=False,
                ch=ch,
            )
    return total


async def count_principals(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    named: memory_names.Named | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The memory versions, current and past, of any writer that name the user (`spellings`,
    lower-cased) as `scrub_principals_by_user` finds them, per census key
    (`<column>:<table>`): a user census's residue, or with `before` (a completed user
    erasure's census) what an erasure run by a build with no `memory_principals.scrub`
    left. Read as the census reads the user's own rows of these tables, with no sequential
    consistency, under the DDL class's deadline as a user census count: no sort key orders
    the rows by a principal, so each table's count of the acts reads the org's whole table,
    and the memories the writer and the resolver are found by are read from the history,
    unless the caller read them (`named`, `memory_names.named_memories` with `before`)."""
    out = {f"{c}:{t}": 0 for t in PRINCIPAL_TABLES for c in MEMORY_PRINCIPALS}
    if not spellings:
        return out
    ch = ch or _default_client()
    bounded = before is not None
    params = _principal_params(org, spellings, before)
    # Aliased apart from the columns: a ClickHouse alias shadows a column of its name.
    counts = ", ".join(f"countIf({memory_act(c, before=bounded)}) AS n_{c}" for c in MEMORY_ACTS)
    anyone = " OR ".join(names_user(c) for c in MEMORY_ACTS)
    with statement_timeout(class_timeout_s("ddl")):
        for table in PRINCIPAL_TABLES:
            row = await ch.query_one(
                f"SELECT {counts} FROM {table} WHERE org = {{org:String}} AND ({anyone})",
                params=params,
            )
            out.update({f"{c}:{table}": int((row or {}).get(f"n_{c}") or 0) for c in MEMORY_ACTS})
        if named is None:
            named = await memory_names.named_memories(org, spellings, before=before, ch=ch)
        for column, where, _, bound in _by_memory(named, params):
            for table in PRINCIPAL_TABLES:
                row = await ch.query_one(
                    f"SELECT count() AS n FROM {table} WHERE {where}", params=bound
                )
                out[f"{column}:{table}"] += int((row or {}).get("n") or 0)
    return out


async def delete_memory_versions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's version history (loom.memory_versions).
    The history exists so a rollback can re-insert an old
    head; after erasure that would resurrect erased content, so the rows go,
    not a tombstone."""
    return await delete_scoped(
        "loom.memory_versions", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def delete_memory_versions_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a user's version history across namespaces (see the
    namespace variant), and the versions of a summary that name one of the user's keys,
    which `memory.history` reads and a rollback re-inserts. After the cache steps:
    they find an answer that quoted a summary by its history."""
    ch = ch or _default_client()
    total = await delete_scoped(
        "loom.memory_versions", org=org, scope_where=UID, params={"uid": user_id}, ch=ch
    )
    for params in await consolidated_slices(org, user_id, ch=ch):
        total += await delete_scoped(
            "loom.memory_versions", org=org, scope_where=CONSOLIDATED_IN, params=params, ch=ch
        )
    return total


# A memory's links to code, the PRs and issues it names, its refs from instruction files,
# and the queue of memory writes the link worker reads.
_CODE_LINK_TABLES = (
    "loom.memory_code_links",
    "loom.memory_event_refs",
    "loom.memory_code_link_queue",
    "loom.memory_instruction_refs",
)


_CURSORS = "loom.code_index_state"
_LINK_CURSOR_NS = "memory_code_links"  # the link worker's cursors (`memory_links.MEMORY_CURSOR_NS`)
_LINK_CURSOR_KEYS = ("queue", "backfill", "sweep", "event_backfill", "event_sweep")
_SEEN_PREFIX = "seen/"  # one checkpoint per repository, its name the org and namespace
_NO_MEMORY = "00000000-0000-0000-0000-000000000000"
# A queue position is (queued_at, version, *IDENTITY); backfill's `after` is an IDENTITY,
# sweep's and each `seen/<org>/<namespace>` checkpoint's a link key. event_backfill holds
# an IDENTITY (`after`) and a queue position (`catch_up`); event_sweep's `after` is a ref
# key.
_QUEUED = 2
_ORG, _NS, _UID = (IDENTITY.index(c) for c in ("org", "namespace", "user_id"))
_LINK_ORG, _LINK_NS = (LINK_KEY.index(c) for c in ("org", "namespace"))
_REF_ORG, _REF_NS = (REF_KEY.index(c) for c in ("org", "namespace"))


def _names_erased(who: Sequence[str], org: str, namespaces: set[str], user_id: str) -> bool:
    """Whether the identity `who` (`IDENTITY`) is of an erased memory: of `org`, and of an
    erased namespace or of the erased user."""
    return who[_ORG] == org and (who[_NS] in namespaces or bool(user_id) and who[_UID] == user_id)


def _scrubbed(key: str, value: str, org: str, namespaces: set[str], user_id: str) -> str | None:
    """The link worker's cursor `key` without the erased memories' identity, None when it
    names none. The cursor stays where it was: the identity it drops only re-reads a
    few rows."""
    data = json.loads(value) if value else None
    names = partial(_names_erased, org=org, namespaces=namespaces, user_id=user_id)

    if key == "queue" and isinstance(data, list) and data and names(data[_QUEUED:]):
        return json.dumps(_position_scrubbed(data))
    if key == "event_backfill" and isinstance(data, dict):
        # before the test for `after` below: its catch-up runs once the scan is done and
        # `after` is gone
        scrubbed = dict(data)
        if (after := data.get("after")) and names(after):
            scrubbed["after"] = _identity_scrubbed(after)
        if (catch_up := data.get("catch_up")) and names(catch_up[_QUEUED:]):
            scrubbed["catch_up"] = _position_scrubbed(catch_up)
        return json.dumps(scrubbed) if scrubbed != data else None
    if not isinstance(data, dict) or not (after := data.get("after")):
        return None
    if key == "backfill" and names(after):
        return json.dumps({**data, "after": _identity_scrubbed(after)})
    is_link_key = key == "sweep" or key.startswith(_SEEN_PREFIX)
    if is_link_key and after[_LINK_ORG] == org and (after[_LINK_NS] in namespaces or user_id):
        kept = [_NO_MEMORY if c == "memory_id" else v for c, v in zip(LINK_KEY, after, strict=True)]
        return json.dumps({**data, "after": kept})
    if (
        key == "event_sweep"
        and after[_REF_ORG] == org
        and (after[_REF_NS] in namespaces or user_id)
    ):
        kept = [_NO_MEMORY if c == "memory_id" else v for c, v in zip(REF_KEY, after, strict=True)]
        return json.dumps({**data, "after": kept})
    return None


def _position_scrubbed(position: Sequence[Any]) -> list[Any]:
    """A queue position with its identity blanked: its time and version are kept."""
    return [*position[:_QUEUED], *[""] * len(IDENTITY)]


def _identity_scrubbed(identity: Sequence[str]) -> list[str]:
    """An identity with only its org and namespace kept."""
    return [v if c in ("org", "namespace") else "" for c, v in zip(IDENTITY, identity, strict=True)]


async def _scrub_link_cursors(
    org: str, namespaces: set[str], user_id: str, ch: _CHClient | None
) -> None:
    """Rewrite the link worker's cursors that name an erased memory, and delete every
    older version of them: one not yet merged away may name it while the current one
    does not. Of the per-repository checkpoints it reads those under each spelling of
    `org`'s name (`state_keys.org_parts`). A checkpoint of another org under one of them
    is left, by the org of the link it holds. No other checkpoint names a memory of this
    org, and every cursor read costs a synchronous delete."""
    ch = ch or _default_client()
    prefixes = [f"{_SEEN_PREFIX}{part}/" for part in org_parts(org)]
    rows: dict[str, dict[str, Any]] = {}
    # The worker writes the `_LINK_CURSOR_KEYS` cursors under the lease this step holds, and
    # only a sequential read is sure to see its last write of them: an older version read
    # here would leave the newest one naming the erased memory.
    with sequential_reads():
        for seen in prefixes:
            found = await ch.query_all(
                f"SELECT state_key, state_value, version FROM {_CURSORS} FINAL "
                "WHERE org = '' AND namespace = {ns:String} "
                "AND (state_key IN {keys:Array(String)} OR startsWith(state_key, {seen:String}))",
                params={"ns": _LINK_CURSOR_NS, "keys": list(_LINK_CURSOR_KEYS), "seen": seen},
            )
            rows.update((str(r["state_key"]), r) for r in found)
    for r in rows.values():
        version = int(r["version"])
        value = _scrubbed(str(r["state_key"]), str(r["state_value"]), org, namespaces, user_id)
        if value is not None:
            version += 1
            await ch.insert(_CURSORS, [_cursor_row(str(r["state_key"]), value, version)])
        await ch.execute(
            f"DELETE FROM {_CURSORS} WHERE org = '' AND namespace = {{ns:String}} "
            "AND state_key = {key:String} AND version < {v:UInt64} "
            "SETTINGS lightweight_deletes_sync = 2",
            params={"ns": _LINK_CURSOR_NS, "key": r["state_key"], "v": version},
        )
    if pg.enabled():
        await _scrub_rescan_entries(org, namespaces, user_id, ch)


async def _scrub_rescan_entries(
    org: str, namespaces: set[str], user_id: str, ch: _CHClient
) -> None:
    """Under Postgres, the rescan entries under the org's name whose `after` names an
    erased memory read their range again from its start, and every older version of the
    entries read is deleted: one insert, and one delete for each group of entries a
    parameter carries, however many entries there are. The entries are read under each
    spelling of the org's name (`state_keys.org_parts`). An entry of another org under
    one of them keeps its `after`, by the org of the identity it holds.
    The worker rescans from its start the scope a rewritten entry's key names, which can
    be another one's, and reads no entry whose key names none. An entry's key names a
    range, never a memory."""
    prefixes = [f"{RESCAN_PREFIX}{part}/" for part in org_parts(org)]
    rows: list[dict[str, Any]] = []
    # The worker writes the entries under the lease this step holds, and a sequential read
    # sees its last write, so each version read is the newest: the delete keeps it alone.
    with sequential_reads():
        for entries in prefixes:
            rows += await ch.query_all(
                f"SELECT state_key, state_value, version FROM {_CURSORS} FINAL "
                "WHERE org = '' AND namespace = {ns:String} "
                "AND startsWith(state_key, {entries:String})",
                params={"ns": _LINK_CURSOR_NS, "entries": entries},
            )
    current: list[tuple[str, int]] = []
    rewritten: list[dict[str, Any]] = []
    for r in rows:
        key, version = str(r["state_key"]), int(r["version"])
        after = json.loads(str(r["state_value"]) or "{}").get("after")
        if after and _names_erased(after, org, namespaces, user_id):
            version += 1
            rewritten.append(_cursor_row(key, "{}", version))
        current.append((key, version))
    if rewritten:
        await ch.insert(_CURSORS, rewritten)
    for part in chunks_multi(sorted(current), widths=_entry_widths):
        await ch.execute(
            f"DELETE FROM {_CURSORS} WHERE org = '' AND namespace = {{ns:String}} "
            "AND state_key IN {keys:Array(String)} "
            "AND (state_key, version) NOT IN {current:Array(Tuple(String, UInt64))} "
            "SETTINGS lightweight_deletes_sync = 2",
            params={"ns": _LINK_CURSOR_NS, "keys": [k for k, _ in part], "current": part},
        )


def _cursor_row(key: str, value: str, version: int) -> dict[str, Any]:
    """A row of the link worker's state (`_CURSORS`)."""
    return {
        "org": "",
        "namespace": _LINK_CURSOR_NS,
        "state_key": key,
        "state_value": value,
        "updated_at": naive_utc_now(),
        "version": version,
    }


def _entry_widths(entry: tuple[str, int]) -> tuple[int, int]:
    """What a rescan entry (key, version) adds to the `keys` and `current` parameters."""
    return rendered_width(entry[0]), rendered_width(entry)


async def _delete_namespace_cursors(org: str, namespaces: set[str], ch: _CHClient) -> None:
    """Under Postgres, the erased namespaces' cursors over their revisions and their rescan
    entries: the next pass reads each namespace from seq 0, past the erased seqs, which
    read empty, and rescans it once its cursor passes a journal floor above zero, which
    erasure keeps. A build that writes names as they are keeps the two under the org's
    and the namespace's names joined as they are. Such a key goes too where it names no
    scope (`state_keys.scope_of`): the worker reads it for none. Where it names a scope it
    is that scope's and stays, since deleting it would restart that scope's cursor or lose
    the rescan it is owed; `_scrub_rescan_entries` rewrites such an entry that names an
    erased memory."""
    keys = {k for ns in namespaces for k in (seq_key(org, ns), rescan_key(org, ns))}
    for prefix in (SEQ_PREFIX, RESCAN_PREFIX):
        as_named = (f"{prefix}{org}/{ns}" for ns in namespaces)
        keys.update(k for k in as_named if scope_of(k, prefix) is None)
    for part in chunks(sorted(keys)):
        await ch.execute(
            f"DELETE FROM {_CURSORS} WHERE org = '' AND namespace = {{ns:String}} "
            "AND state_key IN {keys:Array(String)} SETTINGS lightweight_deletes_sync = 2",
            params={"ns": _LINK_CURSOR_NS, "keys": part},
        )


async def delete_code_links_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a namespace's memory-to-code links, PR and issue refs, instruction-file
    refs and queued writes: they carry the memories' keys."""
    n = 0
    for table in _CODE_LINK_TABLES:
        n += await count_then_mutate(
            table,
            count_where="org = {org:String} AND namespace = {ns:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": namespace},
            final=False,
            ch=ch,
        )
    names = {namespace} if isinstance(namespace, str) else set(namespace)
    if pg.enabled():
        await _delete_namespace_cursors(org, names, ch or _default_client())
    await _scrub_link_cursors(org, names, "", ch)
    return n


async def delete_ontology_code_refs_by_namespace(
    org: str, code_namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Hard-delete the vocabulary refs anchored in the code namespaces, every version: they
    copy the code's declaration heads and member lines. The caller holds their refs
    leases (`ontology_refs.purge_leases`)."""
    where = "org = {org:String} AND code_namespace = {ns:String}"
    return await count_then_mutate(
        "loom.ontology_code_refs",
        count_where=where,
        mutation="DELETE",
        mutation_where=where,
        params={"org": org, "ns": list(code_namespaces)},
        final=False,
        ch=ch,
    )


async def delete_code_links_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a user's memory-to-code links, PR and issue refs, instruction-file refs
    and queued writes across namespaces."""
    n = 0
    for table in _CODE_LINK_TABLES:
        n += await count_then_mutate(
            table,
            count_where="org = {org:String} AND user_id = {uid:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND user_id = {uid:String}",
            params={"org": org, "uid": user_id},
            final=False,
            ch=ch,
        )
    await _scrub_link_cursors(org, set(), user_id, ch)
    return n


async def delete_derived_facts_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a user's per-occurrence derived facts across namespaces."""
    return await count_then_mutate(
        "loom.derived_facts",
        count_where="org = {org:String} AND user_id = {uid:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND user_id = {uid:String}",
        params={"org": org, "uid": user_id},
        final=False,
        ch=ch,
    )


async def delete_memory_reinforcement_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a user's folded reinforcement rows across namespaces."""
    return await count_then_mutate(
        "loom.memory_reinforcement",
        count_where="org = {org:String} AND user_id = {uid:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND user_id = {uid:String}",
        params={"org": org, "uid": user_id},
        final=False,
        ch=ch,
    )


async def delete_memory_folds_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Hard-delete a user's folded rows across namespaces, a shadow's included."""
    return await count_then_mutate(
        "loom.memory_folds",
        count_where="org = {org:String} AND user_id = {uid:String}",
        mutation="DELETE",
        mutation_where="org = {org:String} AND user_id = {uid:String}",
        params={"org": org, "uid": user_id},
        final=False,
        ch=ch,
    )


async def delete_documents_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the namespace's whole-document rows, every version."""
    return await count_then_mutate(
        "loom.documents",
        count_where=ORG_NS,
        mutation="DELETE",
        mutation_where=ORG_NS,
        params={"org": org, "ns": namespace},
        ch=ch,
    )


async def delete_label_heads_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the label head of each of the namespace's documents
    (`loom.document_label_heads`), every row its view wrote, after the documents step:
    a step of its own (`document_label_heads.delete`), so a saga that completed without it
    names no such step (`loom erasure-re-verify --completed-since`)."""
    return await count_then_mutate(
        LABEL_HEADS_TABLE,
        count_where=ORG_NS,
        mutation="DELETE",
        mutation_where=ORG_NS,
        params={"org": org, "ns": namespace},
        final=False,
        ch=ch,
    )


# Another writer's live versions of a document whose newest version is the user's:
# what deleting the user's rows would otherwise bring back. `docs` holds the
# documents read before the user's rows are deleted, each as
# `cityHash64(namespace, source_uri)`: nothing bounds a stored URI.
_USERS_DOCUMENTS = (
    "SELECT DISTINCT cityHash64(namespace, source_uri) AS h FROM loom.documents FINAL"
    " WHERE org = {org:String} AND user_id = {uid:String}"
)
_REPLACED_BY_USER = (
    "org = {org:String} AND user_id != {uid:String} AND superseded_at IS NULL"
    " AND cityHash64(namespace, source_uri) IN {docs:Array(UInt64)}"
)


async def supersede_replaced_by_user(
    org: str, user_id: str, *, stamped_before: datetime | None = None, ch: _CHClient
) -> None:
    """Supersede another writer's versions that one of the user's replaced, so none reads
    as live again once the user's rows are deleted. With `stamped_before`, only where the
    user's version was superseded by then (`stamped.delete_stamped`)."""
    held, held_params = doc_filter_sql("loom.documents")
    newest = _USERS_DOCUMENTS + held  # a held document's hash is never bound
    params: dict[str, Any] = {"org": org, "uid": user_id, **held_params}
    if stamped_before is not None:
        newest += " AND superseded_at <= {cut:DateTime}"
        params["cut"] = stamped_before
    for part in chunks(hashes(await ch.query_all(newest, params=params))):
        await count_then_mutate(
            "loom.documents",
            count_where=_REPLACED_BY_USER,
            mutation="UPDATE superseded_at = {now:DateTime}",
            mutation_where=_REPLACED_BY_USER,
            params={"org": org, "uid": user_id, "docs": part},
            final=False,  # those versions are hidden under FINAL until the delete
            ch=ch,
        )


async def delete_documents_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete every version of the documents the user wrote, in any namespace of the org,
    after superseding another writer's versions that one of theirs replaced."""
    ch = ch or _default_client()
    await supersede_replaced_by_user(org, user_id, ch=ch)
    return await count_then_mutate(
        "loom.documents",
        count_where=ORG_UID,
        mutation="DELETE",
        mutation_where=ORG_UID,
        params={"org": org, "uid": user_id},
        final=False,  # every version the user wrote, the replaced ones too
        ch=ch,
    )


async def delete_label_heads_by_user(
    org: str,
    user_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Delete the label head rows the user wrote (`loom.document_label_heads`), in any
    namespace of the org: the user saga's `document_label_heads.delete`, after the
    documents step. A document whose newest row was the user's is then judged by another
    writer's older head row while the table holds it unmerged, and has no head once a
    merge has dropped that row, until its next write: none of its held values is listed
    or counted then where the caller's labels hide rows of the namespace. The supersede
    before the documents' delete updates their rows in place, which no view sees: that
    older head row keeps no `superseded_at`, which the label term does not read."""
    return await count_then_mutate(
        LABEL_HEADS_TABLE,
        count_where=ORG_UID,
        mutation="DELETE",
        mutation_where=ORG_UID,
        params={"org": org, "uid": user_id},
        final=False,  # every row the view wrote, the older ones too
        ch=ch,
    )


# The scope of a saga as the label heads and documents both hold it: a namespace saga's
# namespaces, or a user saga's own rows; with `reach`, the rows of its one namespace a
# label reach reached and its plan admits, by the step's own filter of them.
def _heads_scope(
    scope_type: str, scope: str | Sequence[str], reach: pg_steps.LabelReach | None = None
) -> tuple[str, dict[str, Any]]:
    if reach is not None:
        (namespace,) = [scope] if isinstance(scope, str) else scope
        return label_steps.reached_where(namespace, reach.sets, reach.entries, reach.admitted)
    if scope_type == "namespace":
        names = [scope] if isinstance(scope, str) else list(scope)
        return "namespace IN {ns:Array(String)}", {"ns": names}
    return "user_id = {uid:String}", {"uid": str(scope)}


# The scope's label head rows whose document holds a row at that version in
# `loom.documents`: a document written since the erasure, or one a legal hold keeps.
def _heads_kept(where: str) -> str:
    return (
        "(namespace, source_uri, version) IN (SELECT namespace, source_uri, version "
        f"FROM loom.documents WHERE org = {{org:String}} AND {where})"
    )


_HEAD_KEY: Final = "cityHash64(namespace, source_uri, version)"
# The most rows that stay one delete of the rows an erasure left binds, a UInt64 key each:
# well inside what a statement's URL carries (`ch_params.URL_PARAM_BYTES`).
LABEL_HEADS_KEPT_MAX: Final = 10_000  # not a setting: keys one statement carries
# Past it, the keys of the rows left one page of the scope at a time.
LABEL_HEADS_LEFT_PAGE: Final = 10_000  # not a setting: keys one statement carries


# The scope's label head rows stamped (`ingested_at`) by the census of the saga that may
# have left them: a head the erasure left copies a row written before its census.
_BY_CENSUS: Final = "ingested_at <= {cut:DateTime}"


async def label_heads_left(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    before: datetime,
    reach: pg_steps.LabelReach | None = None,
    ch: _CHClient | None = None,
) -> int:
    """How many of the scope's label head rows stamped at or before `before`, the census
    of the saga, have no row of their document at that version in `loom.documents`: what
    an erasure run by a build with no `document_label_heads.delete` step left (a release
    of held documents after the census: `label_heads_left_at`). A document written after
    the census keeps its head, whatever became of its row. With `reach`, of the scope's
    one namespace only the heads of the rows a label reach reached and its plan admits
    there, as the step takes them (`steps_labels.reached_where`): what such a build's
    label reach left in a namespace it reached, and no more. Read as a decision,
    sequentially consistent, which matters only for a row stamped before the census that
    landed late: a replica behind it would count its head, and the delete would take it."""
    client = ch or _default_client()
    where, params = _heads_scope(scope_type, scope, reach)
    with sequential_reads(), decision_reads():
        row = await client.query_one(
            f"SELECT count() AS n FROM {LABEL_HEADS_TABLE} WHERE org = {{org:String}} "
            f"AND {where} AND {_BY_CENSUS} AND NOT {_heads_kept(where)}",
            params={"org": org, **params, "cut": before},
        )
    return int((row or {}).get("n") or 0)


async def delete_label_heads_left(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    before: datetime,
    reach: pg_steps.LabelReach | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete the scope's label head rows `label_heads_left` counts, with `reach` those of
    the rows a label reach reached and its plan admits alone. Every statement keeps to the
    heads stamped at or before `before`, the saga's census, so a document written after
    it keeps its head, whatever a read saw of it. One delete binds the keys of those heads
    that stay (`_heads_kept`), usually few, and holds none of the rows it deletes; past
    `LABEL_HEADS_KEPT_MAX` of them, the keys of the rows left are read in key order and
    deleted a page at a time, each page after the last key of the one before, so the reads
    end whatever a delete takes. Both reads take the legal hold filter the run is under
    (`beside_holds`), as the delete does: a run of a held scope's pages lists only the
    rows it may delete, and under one page's filter the rows that stay are that page's
    alone. Every statement is a decision, its reads sequentially consistent. The one
    delete takes the head of a row stamped before the census that lands between its read
    of the rows that stay and the delete, as a publication the Postgres authority makes
    late: that row has no head until its next write, which keeps its held values out. A
    page's delete takes only the keys its read found left. The rows deleted."""
    client = ch or _default_client()
    where, params = _heads_scope(scope_type, scope, reach)
    params = {**params, "cut": before}
    bound = f"{where} AND {_BY_CENSUS}"
    held, held_params = doc_filter_sql(LABEL_HEADS_TABLE)
    scoped = {"org": org, **params, **held_params}
    with sequential_reads(), decision_reads():
        kept = await client.query_all(
            f"SELECT DISTINCT {_HEAD_KEY} AS k FROM {LABEL_HEADS_TABLE} "
            f"WHERE org = {{org:String}} AND {bound} AND {_heads_kept(where)}{held} "
            "LIMIT {n:UInt32}",
            params={**scoped, "n": LABEL_HEADS_KEPT_MAX + 1},
        )
        if len(kept) <= LABEL_HEADS_KEPT_MAX:
            keys = sorted(int(r["k"]) for r in kept)
            term, bind = none_of(_HEAD_KEY, keys, "kept", of="UInt64")
            return await delete_scoped(
                LABEL_HEADS_TABLE,
                org=org,
                scope_where=f"{bound} AND {term}",
                params={**params, **bind},
                ch=client,
            )
        deleted, past = 0, ""
        paged: dict[str, Any] = {**scoped, "n": LABEL_HEADS_LEFT_PAGE}
        while True:
            page = await client.query_all(
                f"SELECT DISTINCT {_HEAD_KEY} AS k FROM {LABEL_HEADS_TABLE} "
                f"WHERE org = {{org:String}} AND {bound} AND NOT {_heads_kept(where)}"
                f"{held}{past} ORDER BY k LIMIT {{n:UInt32}}",
                params=paged,
            )
            if not page:
                return deleted
            keys = [int(r["k"]) for r in page]
            deleted += await delete_scoped(
                LABEL_HEADS_TABLE,
                org=org,
                scope_where=f"{bound} AND {_HEAD_KEY} IN {{keys:Array(UInt64)}}",
                params={**params, "keys": keys},
                ch=client,
            )
            if len(page) < LABEL_HEADS_LEFT_PAGE:
                return deleted
            past = f" AND {_HEAD_KEY} > {{after:UInt64}}"
            paged["after"] = keys[-1]


def _heads_at(user_id: str | None) -> str:
    """The namespace's label head rows at `{uris}`, the user's alone for `user_id`."""
    return "namespace = {ns:String} AND source_uri IN {uris:Array(String)}" + (
        " AND user_id = {uid:String}" if user_id else ""
    )


def _head_gone(user_id: str | None) -> str:
    """A label head row at `{uris}` whose document holds no row at that version, of the
    user's alone for `user_id`: another writer's row at the same version keeps the
    other writer's head, not the user's."""
    return (
        "(source_uri, version) NOT IN (SELECT source_uri, version FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri IN {uris:Array(String)}"
        + (" AND user_id = {uid:String}" if user_id else "")
        + ")"
    )


async def label_heads_left_at(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    *,
    user_id: str | None = None,
    ch: _CHClient | None = None,
) -> int:
    """How many label head rows of the namespace's documents at `source_uris` (the
    user's alone, for `user_id`) have no row of their document at that version in
    `loom.documents`: what a release of held documents by a build with no
    `document_label_heads.delete` step left. Read as a decision, sequentially
    consistent, as `label_heads_left`."""
    client = ch or _default_client()
    n = 0
    for part in chunks(sorted(set(source_uris))):
        params = {"org": org, "ns": namespace, "uris": part}
        if user_id:
            params["uid"] = user_id
        with sequential_reads(), decision_reads():
            row = await client.query_one(
                f"SELECT count() AS n FROM {LABEL_HEADS_TABLE} WHERE org = {{org:String}} "
                f"AND {_heads_at(user_id)} AND {_head_gone(user_id)}",
                params=params,
            )
        n += int((row or {}).get("n") or 0)
    return n


async def delete_label_heads_left_at(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    *,
    user_id: str | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete the rows `label_heads_left_at` counts: for each part of `source_uris` one
    parameter carries, the keys of its rows left are read and bound, so no delete holds
    a subquery, which a replicated table refuses. The read takes the legal hold filter
    the run is under (`beside_holds`), as the delete does. Every statement is a
    decision, its reads sequentially consistent. The rows deleted."""
    client = ch or _default_client()
    held, held_params = doc_filter_sql(LABEL_HEADS_TABLE)
    deleted = 0
    for part in chunks(sorted(set(source_uris))):
        params: dict[str, Any] = {"ns": namespace, "uris": part}
        if user_id:
            params["uid"] = user_id
        with sequential_reads(), decision_reads():
            rows = await client.query_all(
                "SELECT DISTINCT cityHash64(source_uri, version) AS k "
                f"FROM {LABEL_HEADS_TABLE} WHERE org = {{org:String}} "
                f"AND {_heads_at(user_id)} AND {_head_gone(user_id)}{held}",
                params={"org": org, **params, **held_params},
            )
            for keys in chunks(sorted(int(r["k"]) for r in rows)):
                deleted += await delete_scoped(
                    LABEL_HEADS_TABLE,
                    org=org,
                    scope_where=f"{_heads_at(user_id)} "
                    "AND cityHash64(source_uri, version) IN {keys:Array(UInt64)}",
                    params={**params, "keys": keys},
                    ch=client,
                )
    return deleted


_Original = tuple[str, str]  # (namespace, sha)

# The (namespace, sha256) of every original the user wrote that no other writer's
# live document shares (two documents with the same bytes share one row), read
# from the record of their uploads (`loom.blob_uploads`: a document version that
# named one may since have been replaced and merged away) and from their
# documents, originals and extraction artifacts alike, so bytes whose catalog
# row never landed are found too. `_users_own_originals` closes the statement.
_USERS_UPLOADED = (
    "SELECT DISTINCT namespace, sha FROM ("
    " SELECT namespace, toString(sha256) AS sha FROM loom.blob_uploads"
    " WHERE org = {org:String} AND user_id = {uid:String}"
)
_USERS_WRITTEN_UNSHARED = (
    " UNION ALL SELECT namespace, blob_path AS sha FROM loom.documents"
    " WHERE org = {org:String} AND user_id = {uid:String} AND blob_path != ''"
    " UNION ALL SELECT namespace, artifact_sha256 AS sha FROM loom.documents"
    " WHERE org = {org:String} AND user_id = {uid:String} AND artifact_sha256 != '')"
    # Not one another writer still needs: the original or artifact of their live
    # document, an original their unexpired upload holds, or one their open ingest job
    # names: the file it was uploaded with, the transcript it reads, the artifact it stored.
    " WHERE (namespace, sha) NOT IN ("
    " SELECT namespace, blob_path FROM loom.documents FINAL"
    " WHERE org = {org:String} AND user_id != {uid:String} AND blob_path != ''"
    " AND superseded_at IS NULL"
    " UNION ALL SELECT namespace, artifact_sha256 FROM loom.documents FINAL"
    " WHERE org = {org:String} AND user_id != {uid:String} AND artifact_sha256 != ''"
    " AND superseded_at IS NULL"
)
_OTHERS_UPLOADS_HOLD = (
    " UNION ALL SELECT namespace, toString(sha256) FROM loom.knowledge_uploads"
    " WHERE org = {org:String} AND user_id != {uid:String} AND expires_at > now64(3)"
)
_OTHERS_INGESTIONS_HOLD = (
    f" UNION ALL SELECT namespace, {INGESTION_SHAS} FROM loom.knowledge_ingestions FINAL"
    " WHERE org = {org:String} AND user_id != {uid:String}"
    " AND state IN ('pending', 'processing')"
)
# Under the Postgres authority the user's upload records are Postgres rows: the originals
# they name are bound (`uploads`) beside loom.blob_uploads, whose rows from before the
# first boot's copy are read still (after a ClickHouse restore, the restored ones too).
_BOUND_UPLOADS = (
    " UNION ALL SELECT tupleElement(p, 1) AS namespace, tupleElement(p, 2) AS sha"
    " FROM (SELECT arrayJoin({uploads:Array(Tuple(String, String))}) AS p)"
)


def _users_own_originals(uploads: list[_Original] | None = None) -> tuple[str, dict[str, Any]]:
    """The statement above, with the legal-hold filter of the block on its outer WHERE,
    whose `sha` is the union's alias: the originals a hold keeps are never read, so neither
    their objects nor their catalog rows are deleted. Under the Postgres authority it leaves
    out the uploads and the jobs, which are Postgres's: `_others_owed_originals` reads other
    users' for the pairs of a batch, so none of theirs is bound into ClickHouse, and a job's
    projection left open after it ended holds nothing; the originals of the user's upload
    records there are `uploads`, bound."""
    others = "" if pg.enabled() else _OTHERS_UPLOADS_HOLD + _OTHERS_INGESTIONS_HOLD
    held, params = doc_filter_sql("loom.document_blobs", sha="sha")
    bound = ""
    if uploads is not None:
        bound, params = _BOUND_UPLOADS, {**params, "uploads": uploads}
    return _USERS_UPLOADED + bound + _USERS_WRITTEN_UNSHARED + others + ")" + held, params


# The catalog rows of those originals, by the pairs bound: reading the subquery
# again could name rows whose objects the step did not delete.
_USERS_OWN_BLOBS = (
    "org = {org:String} AND (namespace, toString(sha256)) IN {pairs:Array(Tuple(String, String))}"
)
_USERS_UNERASED = ORG_UID + " AND blob_path != '' AND blob_erased_at IS NULL"


async def _erasure_bucket(
    org: str,
    ch: _CHClient,
    *,
    namespaces: Sequence[str] = (),
    pairs: Sequence[_Original] = (),
) -> str:
    """The bucket the objects of the scope, `namespaces` or else the originals `pairs`,
    are deleted from ('' for none configured). The step fails closed when a row of the
    scope names an object it cannot reach: no bucket is configured, or the row's object
    lies outside the configured bucket and prefix (written under a former setting)."""
    bucket = settings.document_s3_bucket
    root = object_store.Location(bucket, object_store.root_prefix()).uri()
    if namespaces:
        scope_where = "org = {org:String} AND " + NS_IN
        params: dict[str, object] = {"org": org, "ns": list(namespaces)}
    else:
        scope_where, params = _USERS_OWN_BLOBS, {"org": org, "pairs": list(pairs)}
    row = await ch.query_one(
        "SELECT countIf(location != '') AS stored,"
        # Four segments below the root, as Loom lays a key out; not matched to the scope.
        " countIf(location != '' AND NOT (startsWith(location, {root:String}) AND"
        " length(splitByChar('/', substring(location, length({root:String}) + 1))) = 4))"
        " AS elsewhere"
        f" FROM loom.document_blobs WHERE {scope_where}",
        params={**params, "root": root},
    )
    stored = int((row or {}).get("stored") or 0)
    elsewhere = int((row or {}).get("elsewhere") or 0)
    if pg.enabled():
        # The catalog is Postgres's; the rows here are the bytes rows and the frozen copy.
        counts = await pg_steps.catalog_scope_counts(
            org, root, namespaces=namespaces, pairs=() if namespaces else pairs
        )
        stored, elsewhere = stored + counts[0], elsewhere + counts[1]
    if stored and not bucket:
        raise RuntimeError(
            "originals of this scope are in an object store and LOOM_DOCUMENT_S3_BUCKET is unset"
        )
    if elsewhere:
        raise RuntimeError(
            f"{elsewhere} original(s) of this scope are outside LOOM_DOCUMENT_S3_BUCKET and"
            " LOOM_DOCUMENT_S3_PREFIX"
        )
    return bucket


async def _listed(
    org: str, pairs: list[_Original], bucket: str
) -> tuple[list[str], list[list[str]]]:
    """Each original's prefix of `pairs` and the keys listed under it; a prefix holds
    a write or two, and the listings share the store's listing threads."""
    prefixes = [object_store.original_prefix(org, ns, sha) for ns, sha in pairs]
    found = await gather_or_cancel(*(object_store.keys_under(bucket, p) for p in prefixes))
    return prefixes, found


# The objects other users' uploads of the same bytes stored or are about to store.
# A record is in before its object, so a read that starts after a listing holds the
# record of every object listed. A record with no location (an older build's) keeps
# nothing. A record younger than the sweep's minimum age may belong to a write whose
# catalog row is still to land: that age outlasts a write.
_OTHERS_UPLOADS = (
    "SELECT namespace, toString(sha256) AS sha, location,"
    " max(created_at) > now64(3) - toIntervalSecond({age:UInt32}) AS young"
    " FROM loom.blob_uploads"
    " WHERE org = {org:String} AND user_id != {uid:String}"
    " AND (namespace, toString(sha256)) IN {pairs:Array(Tuple(String, String))}"
    " AND location != ''"
    " GROUP BY namespace, sha, location"
)


class _Upload(NamedTuple):
    original: _Original
    location: str
    young: bool


async def _others_uploads(
    org: str, user_id: str, pairs: list[_Original], ch: _CHClient
) -> list[_Upload]:
    """The objects other users' upload records of `pairs` locate: under the Postgres
    authority, Postgres's."""
    if pg.enabled():
        found = await pg_steps.others_uploads(
            org, user_id, pairs, settings.document_blob_min_age_seconds
        )
        return [_Upload(original, location, young) for original, location, young in found]
    rows = await ch.query_all(
        _OTHERS_UPLOADS,
        params={
            "org": org,
            "uid": user_id,
            "pairs": pairs,
            "age": settings.document_blob_min_age_seconds,
        },
    )
    return [
        _Upload((str(r["namespace"]), str(r["sha"])), str(r["location"]), bool(r["young"]))
        for r in rows
    ]


async def _others_locations(
    org: str, user_id: str, pairs: list[_Original], ch: _CHClient
) -> set[str]:
    return {u.location for u in await _others_uploads(org, user_id, pairs, ch)}


async def _named(org: str, pairs: list[_Original], ch: _CHClient) -> set[tuple[_Original, str]]:
    """The objects the catalog rows of `pairs` name, with their original: under the
    Postgres authority, Postgres's."""
    if pg.enabled():
        return await pg_steps.catalog_named(org, pairs)
    rows = await ch.query_all(
        "SELECT DISTINCT namespace, toString(sha256) AS sha, location FROM loom.document_blobs"
        f" WHERE {_USERS_OWN_BLOBS} AND location != ''",
        params={"org": org, "pairs": pairs},
    )
    return {((str(r["namespace"]), str(r["sha"])), str(r["location"])) for r in rows}


async def _erase_user_objects(
    org: str, user_id: str, pairs: list[_Original], bucket: str, ch: _CHClient
) -> list[str]:
    """Delete every object holding bytes of the originals `pairs` names (each write
    of them, named by a row or not) but those another user's upload record locates,
    and check the store kept none it deleted. Returns the locations deleted."""
    prefixes, found = await _listed(org, pairs, bucket)
    others = await _others_locations(org, user_id, pairs, ch)  # after the listing it decides
    doomed = [
        k for keys in found for k in keys if object_store.Location(bucket, k).uri() not in others
    ]
    await object_store.delete(bucket, doomed)
    # Only the deleted keys are recounted: another user's write may land under a prefix.
    gone = set(doomed)
    touched = [p for p, keys in zip(prefixes, found, strict=True) if gone.intersection(keys)]
    again = await gather_or_cancel(*(object_store.keys_under(bucket, p) for p in touched))
    left = len(gone.intersection(k for keys in again for k in keys))
    if left:
        raise object_store.ObjectStoreError(
            f"the object store still holds {left} erased object(s)", operation="erase"
        )
    return [object_store.Location(bucket, k).uri() for k in doomed]


async def _kept(
    org: str, user_id: str, pairs: list[_Original], ch: _CHClient
) -> dict[_Original, set[str]]:
    """The writes the delete of `pairs`' catalog rows keeps, by original: each one
    another user's upload record locates, where a row read here names it or the record
    is young enough that its row may still land. The rows are read first: a row's
    record is in before it. A write is its id, the last segment of its location: a
    uuid, so one id is one write."""
    named = await _named(org, pairs, ch)
    kept: dict[_Original, set[str]] = {}
    for up in await _others_uploads(org, user_id, pairs, ch):
        if up.young or (up.original, up.location) in named:
            kept.setdefault(up.original, set()).add(up.location.rsplit("/", 1)[-1])
    return kept


async def _delete_user_rows(
    org: str,
    user_id: str,
    pairs: list[_Original],
    bucket: str,
    ch: _CHClient,
    *,
    rows_only: bool = False,
) -> int:
    """Delete the catalog rows of `pairs` but those naming a write another user's
    upload record locates, so that user's row stays while their document is still to
    land. The kept writes are read right before the mutation and bound by value, as a
    replicated table refuses a subquery in a mutation. An old record binds a write only
    when a row names it; a young one binds its write either way, so an original binds
    one write per upload other users made of it within the sweep's minimum age. The
    batch splits where those outgrow one parameter, each later part read again right
    before its delete. One original's writes alone (about 1,800 of them) fail the step
    until they age. Under the Postgres authority the catalog rows are Postgres's, deleted
    after this table's (the bytes rows, and the rows the first boot copied) by the same
    rule, which the delete itself reads there. With `rows_only` Postgres's stay."""
    kept = await _kept(org, user_id, pairs, ch) if bucket else {}

    def widths(pair: _Original) -> tuple[int, int]:
        return rendered_width(pair), sum(rendered_width(w) for w in kept.get(pair, ()))

    where = _USERS_OWN_BLOBS + " AND splitByChar('/', location)[-1] NOT IN {kept:Array(String)}"
    n = 0
    for i, part in enumerate(chunks_multi(pairs, widths=widths)):
        part_kept = await _kept(org, user_id, part, ch) if bucket and i else kept
        keep = sorted({w for pair in part for w in part_kept.get(pair, ())})
        if not fits(keep):
            raise RuntimeError(
                f"other users' uploads keep {len(keep)} writes of {len(part)} original(s),"
                " more than one ClickHouse parameter carries: each upload of the same bytes"
                f" in the last {settings.document_blob_min_age_seconds} s keeps one; retry"
                " once they are older"
            )
        # A mutation: a row from before a store switch holds its bytes in `data`.
        n += await count_then_mutate(
            "loom.document_blobs",
            count_where=where,
            mutation="DELETE",
            mutation_where=where,
            params={"org": org, "pairs": part, "kept": keep},
            final=False,
            ch=ch,
        )
    if pg.enabled() and not rows_only:
        n += await pg_steps.delete_user_catalog_rows(org, user_id, pairs)
    return n


async def _clear_unnamed_user_objects(
    org: str, user_id: str, pairs: list[_Original], bucket: str, ch: _CHClient
) -> list[str]:
    """After the batch's rows are gone: delete the objects under `pairs`' prefixes
    that no catalog row names and no other user's upload record locates. A write
    whose row the mutation took is one; a write whose row is in by the read below
    keeps its object, and so does another user's write still in flight. Returns the
    locations deleted."""
    _, found = await _listed(org, pairs, bucket)
    keys = [k for listed in found for k in listed]
    if not keys:
        return []
    # Both reads after the listing they decide.
    keep = {loc for _, loc in await _named(org, pairs, ch)}
    keep |= await _others_locations(org, user_id, pairs, ch)
    unnamed = [k for k in keys if object_store.Location(bucket, k).uri() not in keep]
    await object_store.delete(bucket, unnamed)
    return [object_store.Location(bucket, k).uri() for k in unnamed]


async def _delete_rows_naming(
    org: str, pairs: list[_Original], gone: list[str], ch: _CHClient
) -> int:
    """Delete the catalog rows of `pairs` naming an object the step deleted: a write
    of the user's bytes, or one with no record, whose row landed after the mutation.
    Left, it would be the original's latest row, and every document of those bytes,
    another user's too, would answer 410. Usually none: no mutation is sent. Under the
    Postgres authority the catalog rows are Postgres's, deleted after this table's."""
    where = _USERS_OWN_BLOBS + " AND location IN {gone:Array(String)}"
    n = 0
    for part in chunks(gone):
        n += await count_then_mutate(
            "loom.document_blobs",
            count_where=where,
            mutation="DELETE",
            mutation_where=where,
            params={"org": org, "pairs": pairs, "gone": part},
            final=False,
            ch=ch,
        )
    if pg.enabled() and gone:
        n += await pg_steps.delete_catalog_rows_naming(org, pairs, gone)
    return n


async def erase_blobs_by_user(
    org: str, user_id: str, *, rows_only: bool = False, ch: _CHClient | None = None
) -> int:
    """Delete the user's uploaded originals no other writer shares (their
    objects first, then the rows naming them), stamp `blob_erased_at` on every
    document of the user's that had one, then delete the record of their
    uploads. Returns the catalog rows deleted.

    With `rows_only`, for a replay after a ClickHouse restore, the originals are those
    the restored ClickHouse rows name, and only this store's rows of them are deleted
    (`_erase_user_originals_by_batch`); the stamp and the delete of loom.blob_uploads
    are ClickHouse's and run as in the erasure's own run.

    The originals are the user's while no other writer's live document names
    the same bytes; each batch is read again right before its delete. Another
    user's upload of the same bytes whose document has not landed yet keeps its
    object and its catalog row, which that user's upload record locates. A write
    whose record carries no location loses them (a service's write records nothing;
    an older build's record has no location), as does any write with the ClickHouse
    store, where the bytes are the row the step deletes.

    Every statement runs with sequential consistency and as a decision statement:
    the pairs decide what is deleted and the counts decide whether a delete is
    sent, while the upload records go by user id at the end, so a replica behind
    a fresh upload would leave its bytes with nothing left to find them by."""
    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        n = await _erase_user_originals_by_batch(org, user_id, ch, rows_only=rows_only)
        await count_then_mutate(
            "loom.documents",
            count_where=_USERS_UNERASED,
            mutation="UPDATE blob_erased_at = {now:DateTime}",
            mutation_where=_USERS_UNERASED,
            params={"org": org, "uid": user_id},
            ch=ch,
        )
        await count_then_mutate(
            "loom.blob_uploads",
            count_where=ORG_UID,
            mutation="DELETE",
            mutation_where=ORG_UID,
            params={"org": org, "uid": user_id},
            final=False,
            ch=ch,
        )
    return n


async def _still_own(
    org: str, user_id: str, pairs: list[_Original], ch: _CHClient
) -> list[_Original]:
    """The originals of `pairs` that are still the user's alone. Under the Postgres
    authority another writer's commit whose document row has not landed (owed, or
    parked) may name one; it is read before ClickHouse, so a row it publishes in
    between is read there."""
    owed = await _others_owed_originals(org, user_id, pairs)
    # Under the Postgres authority each of `pairs` came from the user's upload records in
    # Postgres or ClickHouse or from their documents: bound, the batch stands for the
    # Postgres records read.
    sql, held_params = _users_own_originals(pairs if pg.enabled() else None)
    rows = await ch.query_all(
        f"SELECT namespace, sha FROM ({sql})"
        " WHERE (namespace, sha) IN {pairs:Array(Tuple(String, String))}",
        params={"org": org, "uid": user_id, "pairs": pairs, **held_params},
    )
    return sorted(pair for r in rows if (pair := (str(r["namespace"]), str(r["sha"]))) not in owed)


async def _others_owed_originals(org: str, user_id: str, pairs: list[_Original]) -> set[_Original]:
    """Under the Postgres authority, which of `pairs` (namespace, sha) the originals and
    extraction artifacts of other writers' unpublished commits in the org are, or the
    originals their open ingestion jobs name or their unexpired uploads hold: one batch's
    worth at most, however many deliveries, jobs or uploads are open. An open job names
    the file it was uploaded with, the transcript it reads and the artifact it stored."""
    # No delivery or job holds an org, or a namespace, Postgres cannot store.
    pairs = [p for p in pairs if not pg.unstorable(list(p))]
    if not pg.enabled() or pg.unstorable([org]) or not pairs:
        return set()
    in_pairs = "(namespace, sha) IN (SELECT * FROM unnest($2::text[], $3::text[]))"
    args: list[Any] = [org, [p[0] for p in pairs], [p[1] for p in pairs]]
    others = ""
    if not pg.unstorable([user_id]):  # else no row is this user's: every one is another's
        others = " AND user_id <> $4"
        args.append(user_id)
    rows = await pg.fetch(
        f"SELECT namespace, sha FROM loom.knowledge_deliveries, {OWED_SHAS} AS sha "
        f"WHERE org = $1 AND {NEEDS_ORIGINAL} AND {in_pairs}{others} "
        f"UNION SELECT namespace, sha FROM loom.knowledge_jobs, {JOB_SHAS} AS sha "
        f"WHERE org = $1 AND {OPEN_JOB} AND {in_pairs}{others} "
        "UNION SELECT namespace, sha256 FROM loom.knowledge_uploads "
        "WHERE org = $1 AND expires_at > now() AND (namespace, sha256) IN "
        f"(SELECT * FROM unnest($2::text[], $3::text[])){others}",
        *args,
    )
    return {(str(r["namespace"]), str(r["sha"])) for r in rows}


async def _erase_user_originals_by_batch(
    org: str, user_id: str, ch: _CHClient, *, rows_only: bool = False
) -> int:
    """The user's originals, read, then a batch at a time, each batch read again right
    before it is deleted, so an original another writer's document named since stays.
    With a bucket, its objects go before and after its rows, but for the writes other
    users' upload records locate, which keep their objects and rows; a row left naming
    a deleted object goes last. Under the Postgres authority the originals of the user's
    upload records are read from Postgres, beside those of loom.blob_uploads, and filtered
    a batch at a time (`_still_own`); each batch's catalog rows are Postgres's, deleted
    where this table's are.
    With `rows_only`, for a replay after a ClickHouse restore: the bucket and Postgres
    were not restored and hold what the user uploaded after the erasure completed, the
    same bytes among it. The originals are those the restored ClickHouse rows name
    alone, with no read of the user's upload records in Postgres, and of each batch
    still the user's alone (`_still_own`, which still reads what other writers' commits,
    jobs and uploads in Postgres owe) only this table's rows are deleted, every one:
    no object is listed or deleted, and no Postgres row."""
    uploads = await pg_steps.uploaded_by(org, user_id) if pg.enabled() and not rows_only else []
    sql, held_params = _users_own_originals()
    rows = await ch.query_all(sql, params={"org": org, "uid": user_id, **held_params})
    pairs = sorted({(str(r["namespace"]), str(r["sha"])) for r in rows} | set(uploads))
    n = 0
    # As many originals per statement as one bound parameter carries.
    for part in chunks(pairs):
        batch = await _still_own(org, user_id, part, ch)
        if not batch:
            continue
        if rows_only:
            n += await _delete_user_rows(org, user_id, batch, "", ch, rows_only=True)
            continue
        bucket = await _erasure_bucket(org, ch, pairs=batch)
        gone: list[str] = []
        if bucket:
            gone = await _erase_user_objects(org, user_id, batch, bucket, ch)
        n += await _delete_user_rows(org, user_id, batch, bucket, ch)
        if bucket:
            gone += await _clear_unnamed_user_objects(org, user_id, batch, bucket, ch)
            n += await _delete_rows_naming(org, batch, gone, ch)
    return n


# The documents of the scope whose original has not been erased yet. One
# predicate for the stamp; a list scope binds as an Array, as
# `count_then_mutate` rewrites it — a list bound to `{ns:String}` is the
# literal "['a', 'b']" and matches nothing.
_UNERASED_BLOBS = (
    "org = {org:String} AND namespace IN {ns:Array(String)}"
    " AND blob_path != '' AND blob_erased_at IS NULL"
)


async def delete_document_blobs_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    rows_only: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """Every uploaded original stored for the scope: every object of the scope
    under its prefixes, then the loom.document_blobs rows. With `rows_only`, for a
    replay after a ClickHouse restore, the rows alone: the bucket was not restored and
    holds what was uploaded into the scope after the erasure completed, so no object is
    listed or deleted."""
    ch = ch or _default_client()
    names = namespaces_of(namespace)
    # Sequential: a replica behind a row naming an object outside the bucket
    # would let the step pass instead of failing closed.
    with sequential_reads():
        bucket = "" if rows_only else await _erasure_bucket(org, ch, namespaces=names)
    if bucket:
        own = set(names)
        f = current_doc_filter()

        def _kept(key: str) -> bool:
            s = object_store.scope_of(key)
            return f is not None and s is not None and f.keeps_object(s[1], s[2])

        def _owned(key: str) -> bool:
            return object_store.in_namespaces(key, org, own) and not _kept(key)

        await object_store.delete_under(
            bucket, [object_store.namespace_prefix(org, n) for n in names], owned=_owned
        )
    return await delete_scoped(
        "loom.document_blobs", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


# Of the hashes bound, those no bytes row of the namespace holds (`location` ''): the
# difference is ClickHouse's. The hashes are in order, as many of a page's as one
# parameter carries, and the first and last bound the read to that part of the table's
# key.
_NO_BYTES_ROW = (
    "SELECT sha FROM (SELECT arrayJoin({shas:Array(String)}) AS sha)"
    " WHERE sha NOT IN (SELECT toString(sha256) FROM loom.document_blobs"
    " WHERE org = {org:String} AND namespace = {ns:String}"
    " AND sha256 >= {first:String} AND sha256 <= {last:String} AND location = '')"
)


def _listable(org: str, namespace: str, row: pg_steps.CatalogRow, bucket: str) -> bool:
    """Whether the stores can show the row's bytes are gone: it names no object, or one a
    listing of the namespace's prefix reaches, under the configured bucket and prefix
    and in the prefix of the row's own original."""
    if not row.location:
        return True
    if not bucket or not row.under_root:
        return False
    key = object_store.Location.parse(row.location).key
    return key.startswith(object_store.original_prefix(org, namespace, row.sha))


async def _stored_in_bucket(
    org: str, namespace: str, first: str, last: str, bucket: str
) -> set[str]:
    """The hashes from `first` to `last` of the namespace's originals with an object in
    the bucket. One range listing of the namespace's prefix answers them
    (`object_store.keys_between`): its keys are in hash order, as a catalog page is. A
    key that is not an original's is left out."""
    keys = await object_store.keys_between(
        bucket,
        object_store.namespace_prefix(org, namespace),
        object_store.original_prefix(org, namespace, first),
        object_store.original_prefix(org, namespace, last),
    )
    return {scope[2] for key in keys if (scope := object_store.scope_of(key)) is not None}


async def _without_bytes(
    org: str, namespace: str, page: Sequence[pg_steps.CatalogRow], bucket: str, ch: _CHClient
) -> list[pg_steps.CatalogRow]:
    """The rows of one page of a namespace's catalog, in hash order, whose bytes are
    gone: those neither store holds bytes of. ClickHouse answers which of the page's
    hashes loom.document_blobs holds no bytes row of, a statement for as many hashes
    as one parameter carries. With a bucket, one range listing then answers which of
    those originals have an object under their prefix, from the first of them to the
    last. A row naming an object no listing reaches is never one (`_listable`): nothing
    shows its bytes are gone."""
    bare: set[str] = set()
    for part in chunks([row.sha for row in page]):
        rows = await ch.query_all(
            _NO_BYTES_ROW,
            params={"org": org, "ns": namespace, "shas": part, "first": part[0], "last": part[-1]},
        )
        bare.update(str(r["sha"]) for r in rows)
    gone = [row for row in page if row.sha in bare and _listable(org, namespace, row, bucket)]
    if not bucket or not gone:
        return gone
    stored = await _stored_in_bucket(org, namespace, gone[0].sha, gone[-1].sha, bucket)
    return [row for row in gone if row.sha not in stored]


async def catalog_rows_without_bytes(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> AsyncIterator[tuple[str, list[pg_steps.CatalogRow]]]:
    """Under the Postgres authority, the catalog rows of the held namespaces
    `namespaces` whose bytes are gone (`_without_bytes`) and whose original no held head
    names: each namespace's catalog in hash order, a page of `pg_erasure_page_rows` at a
    time, as (namespace, the page's rows). One walk for the namespace's step, which
    deletes the rows of a page before it asks for the next, and for its census, which
    counts them a page at a time. Read sequentially consistent, as a decision: a replica
    behind a bytes row, or a short answer, would name an original that is stored. A page
    with a row whose bytes are gone asks which of those originals a held head names
    (`steps_held.held_originals_among`: Postgres once, then ClickHouse with one
    statement per 64 KiB of hashes), after one read of the namespace's holds for the
    walk: a hold keeps the catalog row and the upload records of an original its
    document names, also where neither store holds the bytes. A failed read or listing
    raises, with nothing of its page answered, and so do holds that cannot be read."""
    ch = ch or _default_client()
    bucket = settings.document_s3_bucket
    root = object_store.Location(bucket, object_store.root_prefix()).uri()
    limit = settings.pg_erasure_page_rows
    for namespace in namespaces:
        after = ""
        holds: held_steps.NamespaceHolds | None = None
        while True:
            page = await pg_steps.catalog_page(org, namespace, after, limit, root)
            if not page:
                break
            with sequential_reads(), decision_reads():
                gone = await _without_bytes(org, namespace, page, bucket, ch)
                if gone:
                    holds = holds or await held_steps.namespace_holds(org, namespace, ch=ch)
                    kept = await held_steps.held_originals_among(
                        org, namespace, [row.sha for row in gone], holds, ch=ch
                    )
                    gone = [row for row in gone if row.sha not in kept]
            if gone:
                yield namespace, gone
            if len(page) < limit:
                break
            after = page[-1].sha


async def delete_catalog_rows_without_bytes(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Beside a legal hold, the catalog rows of the scope's held namespaces
    (`steps_pg.held_namespaces_in`) whose bytes are gone and whose original no held head
    names, each page's with the upload records of its originals: `documents.tombstone`
    erased those originals, and the documents that named them are deleted, so the stores
    are what says which they are. An original whose bytes stay keeps its row, and so
    does one a held head names. Nothing with no hold, where `pg_document_catalog.delete`
    deletes every row of the scope. The rows deleted."""
    held = pg_steps.held_namespaces_in(namespaces_of(namespace))
    n = 0
    async for ns, gone in catalog_rows_without_bytes(org, held, ch=ch):
        n += await pg_steps.delete_catalog_rows_as_read(org, ns, gone)
    return n


async def delete_blob_uploads_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The record of who uploaded the scope's originals (loom.blob_uploads)."""
    return await delete_scoped(
        "loom.blob_uploads", org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch
    )


async def stamp_blobs_erased(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Stamp `blob_erased_at` on the scope's documents whose originals were
    deleted, when any is unstamped: counted, then a mutation tagged and awaited
    like every other saga statement, so a resumed step waits for its own
    pending stamp."""
    return await count_then_mutate(
        "loom.documents",
        count_where=_UNERASED_BLOBS,
        mutation="UPDATE blob_erased_at = {now:DateTime}",
        mutation_where=_UNERASED_BLOBS,
        params={"org": org, "ns": namespaces_of(namespace)},
        ch=ch,
    )


# The ingestion tables (`loom.knowledge_uploads`, `loom.knowledge_ingestions`,
# `loom.knowledge_ingest_cancels`): a file name, a title, a description and
# metadata, and who asked, so they go with the documents of the scope; the
# datasets an ingest typed from the file's tables (`loom.datasets`,
# `loom.dataset_rows`), the file's cell values; and the values the secret screen held
# out of the scope's documents (`loom.knowledge_held_items`), sealed, with previews.
_INGESTION_TABLES = (
    "loom.knowledge_uploads",
    "loom.knowledge_ingestions",
    "loom.knowledge_ingest_cancels",
    "loom.datasets",
    "loom.dataset_rows",
    "loom.knowledge_held_items",
)


async def delete_ingestions_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    n = 0
    for table in _INGESTION_TABLES:
        n += await delete_scoped(table, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)
    return n


# A cancel the user asked for on another writer's open job still cancels it: the row is
# copied without the user's identity before the user's rows go. Under the Postgres authority
# a cancel is the job's `cancel_requested_at` in loom.knowledge_jobs, which names no one, and
# no request path or worker reads this table, so nothing is copied.
_KEEP_OTHERS_CANCELS = (
    "INSERT INTO loom.knowledge_ingest_cancels (org, namespace, ingestion_id, requested_at)"
    " SELECT org, namespace, ingestion_id, requested_at FROM loom.knowledge_ingest_cancels"
    " WHERE org = {org:String} AND user_id = {uid:String}"
    " AND (namespace, ingestion_id) IN ("
    "SELECT namespace, ingestion_id FROM loom.knowledge_ingestions FINAL"
    " WHERE org = {org:String} AND user_id != {uid:String}"
    " AND state IN {open:Array(String)})"
)


async def delete_ingestions_by_user(org: str, user_id: str, *, ch: _CHClient | None = None) -> int:
    ch = ch or _default_client()
    f = current_doc_filter()
    # Sequential: a replica behind the cancel or the job would copy nothing, and the
    # delete below still takes the cancel. A release runner or an erasable page deletes
    # no cancel (the pending tables take ` AND 0` under its filter), so it copies none.
    if not pg.enabled() and (f is None or f.mode != "include"):
        with sequential_reads():
            await ch.execute(
                _KEEP_OTHERS_CANCELS,
                params={"org": org, "uid": user_id, "open": list(OPEN_STATES)},
            )
    n = 0
    for table in _INGESTION_TABLES:
        n += await count_then_mutate(
            table,
            count_where=ORG_UID,
            mutation="DELETE",
            mutation_where=ORG_UID,
            params={"org": org, "uid": user_id},
            final=False,
            ch=ch,
        )
    return n


async def own_uploaded_originals(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> list[_Original]:
    """Under the Postgres authority, of the originals the user's upload records name, those
    still the user's alone (`_still_own`), a batch at a time: the originals whose catalog
    rows `pg_document_catalog.delete` deletes again, as a Postgres restore can bring back
    those `documents.tombstone` deleted. Read sequentially consistent and as a decision,
    as the step it follows reads."""
    ch = ch or _default_client()
    own: list[_Original] = []
    with sequential_reads(), decision_reads():
        for part in chunks(await pg_steps.uploaded_by(org, user_id)):
            own += await _still_own(org, user_id, part, ch)
    return own
