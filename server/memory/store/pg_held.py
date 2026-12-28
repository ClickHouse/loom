"""Held writes under the Postgres authority (`loom.memory_held_writes`).

A `memory.set` or `memory.update_by_id` whose embedding failed, or a `memory.set` whose
admission check reached `pg_admission_deadline_ms`, is stored here instead of
answering 503: not a revision, with no delivery, so no publisher sends it and no read
serves its value. `hold` stores one under the same scope locks a commit takes, so a hold
that commits before a page of an erasure of its scope is deleted by the erasure, and one
tried while a page holds them is refused; its answer is the idempotency key's in the same
transaction, so a retry replays it. A verdict later replaces `held`, and the request is
cleared then (docs/architecture/storage-authority.md#held-writes).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

import asyncpg

from server.core import governance_journal, idempotency, pg, request_work
from server.core.datetimes import as_aware_utc, naive_utc_now, to_naive_utc_second
from server.core.sealed_columns import SealedColumn
from server.core.secrets_at_rest import resealed, seal, unseal
from server.memory.domain import protection
from server.memory.domain.lock import REFUSES
from server.memory.domain.protection import Protection
from server.memory.store import refusals
from server.memory.store.rows import IDENTITY_COLUMNS, IdentityKey, _hydrate, identity_key
from server.settings import settings

# The advisory lock of an org's holds (`$1`, the org): they take turns under it to count the
# bounds and store.
_HOLD_LOCK = "hashtextextended('loom.held/' || $1::text, 0)"


class _NoTurn(Exception):
    """The org's hold lock not taken within the lock timeout or the statement timeout,
    whichever ends the wait first."""


_KEY = (
    "org = $1 AND namespace = $2 AND agent = $3 AND user_id = $4 AND session_id = $5 "
    "AND memory_key = $6"
)


# The purpose a held write's signing key identity is sealed for.
SIGNING_PURPOSE = "held-write-signing-key"
# Where an undecided held write keeps it, as the reseal's check and the doctor's count of
# stored values read it (`server.cli.secrets`). Not in `sealed_columns`' registry:
# `reseal_signing` seals it again one row per statement.
SIGNING_COLUMN: Final = SealedColumn(
    "loom.memory_held_writes",
    "principal",
    SIGNING_PURPOSE,
    ("org", "held_id"),
    path=("signing_authority",),
    listed=False,
    why_unlisted="a held write's signing key identity, no credential",
)


def sealed_signing(signing: Mapping[str, Any]) -> str:
    """A held write's signing key identity, sealed as its stored claims keep it."""
    return seal(SIGNING_PURPOSE, json.dumps(signing))


@dataclass(frozen=True)
class HeldWrite:
    """A write to hold: its key, the op and its validated input (a `memory.set`'s `only_for`
    line in its tags), the writer's claims and the provenance its commit stamps, the hash
    of its value and why it is held."""

    key: IdentityKey
    operation: str
    request: Mapping[str, Any]
    principal: Mapping[str, Any]
    actor: str
    source_class: str
    content_sha256: str
    reason: str
    # The head a revision (memory.update_by_id) read, as (memory_id, version): held only
    # while that head is the key's, as its commit would check.
    over_head: tuple[str, int] | None = None
    # When the write path judged its head's expiry live, which the write keeps if it sends
    # none; None for the hold's own clock.
    as_of: datetime | None = None
    # The run the request's ledger row names, which the admission's ledger row names too.
    run_id: str = ""
    # The transport the request came over (`invocation.call_transport`), which its replay
    # runs under, so a person's own call is judged as one (`reviewers.own_call`).
    transport: str = ""
    # The label a memory.set's op computed (`labels.label_json`), which its replay stores
    # its row with; None for none.
    label: Mapping[str, Any] | None = None


async def hold(write: HeldWrite, answer: Mapping[str, Any]) -> str | None:
    """Store `write` and, when the request claimed an idempotency key, `answer` as that
    key's answer, returning its held id. None, with nothing stored, for a write that is
    not held (docs/architecture/storage-authority.md#held-writes). Raises the refusal a
    commit of it would raise, and IdempotencyFenced when the key is no longer the
    request's."""
    from server.memory.store import pg_memory  # which imports this module

    if pg.unstorable(
        [*write.key, write.actor, write.run_id, dict(write.request), dict(write.principal)]
    ):
        return None  # text Postgres cannot store: the commit refuses it too
    if pg.unstorable_key(write.key):
        return None  # too long for the heads' key index, which takes all six columns
    org, namespace, agent, user_id, session_id, memory_key = write.key
    if namespace in pg_memory.POLICY_SCOPE_NAMES:
        return None  # the org's policy scope, which holds no memory: the commit refuses it
    held_id = uuid.uuid4()
    try:
        async with pg.transaction() as conn:
            await pg.bound_lock_waits(conn)
            # The org's holds take turns; taken before any other lock, so a waiting hold
            # blocks no commit, erasure or redaction.
            try:
                await conn.execute(f"SELECT pg_advisory_xact_lock({_HOLD_LOCK})", org)
            except (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError):
                raise _NoTurn from None
            # Scope admission locks: an erasure of it holds them alone (RefusalLocked).
            await refusals.lock_postgres(
                conn, [{"org": org, "namespace": namespace, "user_id": user_id}]
            )
            # Refusal check under these locks, before the generation row, as a commit does.
            policy_row = dict(zip(IDENTITY_COLUMNS, write.key, strict=True))
            value = write.request.get("value")
            await refusals.check_postgres(conn, [refusals.content_policy_row(policy_row, value)])
            per_namespace = settings.pg_held_writes_per_namespace
            per_org = settings.pg_held_writes_per_org
            counts = await conn.fetchrow(
                "SELECT (SELECT count(*) FROM (SELECT 1 FROM loom.memory_held_writes "
                "  WHERE org = $1 AND namespace = $2 AND verdict = 'held' LIMIT $3) n) AS ns, "
                "(SELECT count(*) FROM (SELECT 1 FROM loom.memory_held_writes "
                "  WHERE org = $1 AND verdict = 'held' LIMIT $4) o) AS org",
                org,
                namespace,
                per_namespace,
                per_org,
            )
            if counts["ns"] >= per_namespace or counts["org"] >= per_org:
                return None
            # Created at 0 so a hold also waits for a first commit in flight.
            await conn.execute(
                "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, 0) "
                "ON CONFLICT (org, scope) DO NOTHING",
                org,
                namespace,
            )
            await conn.execute(
                "SELECT 1 FROM loom.scope_generations WHERE org = $1 AND scope = $2 FOR SHARE",
                org,
                namespace,
            )
            # With the expiry a write that sends none keeps: that of a head the write path
            # reads (not a tombstone), live when it judged it (`held_admission`).
            base = await conn.fetchrow(
                "SELECT seq, memory_id, version, CASE WHEN row->>'tombstoned_at' IS NULL "
                "  AND (row->>'expires_at')::timestamp "
                "    > coalesce($7::timestamp, now() AT TIME ZONE 'UTC') "
                "  THEN jsonb_build_object('expires_at', row->>'expires_at', "
                "    'on_expire', coalesce(row->>'on_expire', ''), "
                "    'expire_reason', coalesce(row->>'expire_reason', '')) END AS kept_expiry "
                f"FROM loom.memory_current WHERE {_KEY}",
                *write.key,
                write.as_of,
            )
            if write.over_head is not None and (
                base is None or (str(base["memory_id"]), int(base["version"])) != write.over_head
            ):
                return None
            await conn.execute(
                "INSERT INTO loom.memory_held_writes (org, held_id, namespace, agent, user_id, "
                "session_id, memory_key, operation, request, principal, actor, source_class, "
                "content_sha256, base_seq, memory_id, reason, kept_expiry, run_id, transport, "
                "label) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, "
                "$15, $16, $17, $18, $19, $20)",
                org,
                held_id,
                namespace,
                agent,
                user_id,
                session_id,
                memory_key,
                write.operation,
                _json(write.request),
                _json(write.principal),
                write.actor,
                write.source_class,
                write.content_sha256,
                int(base["seq"]) if base else 0,
                base["memory_id"] if base else None,
                write.reason,
                base["kept_expiry"] if base else None,
                write.run_id,
                write.transport,
                None if write.label is None else _json(write.label),
            )
            claim = idempotency.bound_key()
            if claim is not None:
                # memory.update_by_id is addressed by a row's id: its answer records the row's
                # namespace, as post_rows does, for `gates.idempotency_check`. post_rows then
                # stores the answer again with the handler's checks (`handler_checks`).
                row_namespace = namespace if write.operation == "memory.update_by_id" else None
                sealed = await idempotency.sealed_answer(
                    conn, *claim[:2], {**answer, "held_id": str(held_id)}
                )
                # A replay runs no handler: the answer records whether this request touched
                # a labelled row, as the transport's store does.
                stored = sealed is not None and await conn.fetchval(
                    "UPDATE loom.idempotency SET state = 'done', status_code = 200, "
                    "response_body = $4, response_headers = '{}', row_namespace = $5, "
                    "touched_labelled = $6, lease_until = NULL "
                    "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 "
                    "AND state = 'running' RETURNING 1",
                    *claim,
                    sealed,
                    row_namespace,
                    request_work.touched_labelled() or None,
                )
                if not stored:
                    raise pg_memory.IdempotencyFenced()
    except _NoTurn:
        return None
    return str(held_id)


# Each statement built on this one supersedes the held writes `o` selects and locks, clears
# their requests, claims and writer, and returns their key and value (`v`), whose text the
# delete refuses as a committed row's (`refusals.held_text_rows`). A verdict takes the time
# it is decided, not its transaction's start: a delete that waited on a lock decides writes
# held meanwhile.
_SUPERSEDE = """
UPDATE loom.memory_held_writes h SET verdict = 'superseded', verdict_at = clock_timestamp(),
  detail = 'deleted', request = '{}', principal = '{}', actor = '', label = NULL
FROM o WHERE (h.org, h.held_id) = (o.org, o.held_id)
RETURNING o.org, o.namespace, o.agent, o.user_id, o.session_id, o.memory_key, o.v
"""
# Every statement that waits for locks on several held writes takes them in this order,
# but a commit's carry of their base, behind the generation rows it holds
# (`pg_held_admission.carry_base`).
# A redaction shares no earlier lock with a forget or a clear, and a user's last erasure
# page reaches namespaces whose generation rows it does not hold, so only this order keeps
# any of them from deadlocking with a redaction
# (docs/architecture/storage-authority.md#held-writes).
_HELD_ORDER = "ORDER BY h.org, h.held_id"
_HELD = (
    "SELECT h.org, h.held_id, h.namespace, h.agent, h.user_id, h.session_id, h.memory_key, "
    "h.request->'value' AS v FROM loom.memory_held_writes h"
)

# A held write whose identity's live head is still the head it was held over (`base_seq`).
_OVER_LIVE_HEAD = """EXISTS (SELECT 1 FROM loom.memory_current c
      WHERE (c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key)
        = (h.org, h.namespace, h.agent, h.user_id, h.session_id, h.memory_key)
        AND c.seq = h.base_seq AND c.row->>'tombstoned_at' IS NULL)"""

# A tombstone's commit (`HeldForget.head`): the writes held to the key of the head it
# tombstones ($1-$6), by the actor $7 when it is not NULL (a code namespace's member deletes
# only what it wrote), but, for a person's kept version ($8), those held over the head still
# live at that identity, the shared version's.
SUPERSEDE_HELD = f"""
WITH o AS ({_HELD}
  WHERE (h.org, h.namespace, h.agent, h.user_id, h.session_id, h.memory_key)
    = ($1, $2, $3, $4, $5, $6) AND h.verdict = 'held'
    AND ($7::text IS NULL OR h.actor = $7) AND NOT ($8::boolean AND {_OVER_LIVE_HEAD})
  {_HELD_ORDER} FOR UPDATE OF h)
{_SUPERSEDE}"""

# A memory.delete of a key as such (`HeldForget.key` in its commit, `forget` for a key with
# no head): the key's writes held under the user ($4) and session ($5, NULL for every
# session), by the actor $6 when it is not NULL, by any agent but one whose agent's live
# head is still the head it was held over (`base_seq`). A write held while its key had no
# head, or over a deleted head, goes even when a head has been written or restored since:
# that head has another seq, as has one a commit revised since, unless that commit carried
# the write's base to it (`pg_memory._carry_and_record_held`: an unpin, a lock).
FORGET_HELD = f"""
WITH o AS ({_HELD}
  WHERE h.org = $1 AND h.namespace = $2 AND h.memory_key = $3 AND h.user_id = $4
    AND ($5::text IS NULL OR h.session_id = $5) AND h.verdict = 'held'
    AND ($6::text IS NULL OR h.actor = $6) AND NOT {_OVER_LIVE_HEAD}
  {_HELD_ORDER} FOR UPDATE OF h)
{_SUPERSEDE}"""

# A redaction (`pg_memory.redact`): the key's ($1-$6) writes still held whose text is the
# redacted version's ($7), refused and their requests, claims and writer cleared.
REFUSE_REDACTED_HELD = f"""
WITH o AS (SELECT h.org, h.held_id FROM loom.memory_held_writes h
  WHERE (h.org, h.namespace, h.agent, h.user_id, h.session_id, h.memory_key)
    = ($1, $2, $3, $4, $5, $6) AND h.verdict = 'held' AND h.content_sha256 = $7
  {_HELD_ORDER} FOR UPDATE OF h)
UPDATE loom.memory_held_writes h SET verdict = 'refused', verdict_at = clock_timestamp(),
  detail = 'redacted', request = '{{}}', principal = '{{}}', actor = '', label = NULL
FROM o WHERE (h.org, h.held_id) = (o.org, o.held_id)
"""


class HeldKey(NamedTuple):
    """A key's held writes under one user, in the order `ANY_HELD` and `FORGET_HELD` take
    it ($1-$5): those a memory.delete of the key as such forgets, or a get reads."""

    org: str
    namespace: str
    memory_key: str
    user_id: str
    session_id: str | None  # None: every session


@dataclass(frozen=True)
class HeldForget:
    """The writes held a tombstone's commit (`memory.delete`'s, `speaker.added`'s)
    supersedes: those to the key of the head it tombstones (`head`, named under its target),
    only `actor`'s when it is set; and for a delete of the key as such, those `FORGET_HELD`
    picks for `key`. A person's `kept` version shares its identity with the shared version
    when both are stored under the person's user, and a write is held under the target, over
    the head there: a delete of the kept one leaves the writes held over the shared version
    while it is live."""

    head: IdentityKey
    key: HeldKey | None = None
    actor: str | None = None
    kept: bool = False


# Whether a write is held to the key ($3) of the namespace ($1, $2) under the user ($4), in
# the session ($5, NULL for every session), by the actor ($6 when it is not NULL): every
# write `SUPERSEDE_HELD` and `FORGET_HELD` may take is one.
ANY_HELD = (
    "SELECT EXISTS (SELECT 1 FROM loom.memory_held_writes WHERE org = $1 AND namespace = $2 "
    "AND memory_key = $3 AND user_id = $4 AND ($5::text IS NULL OR session_id = $5) "
    "AND ($6::text IS NULL OR actor = $6) AND verdict = 'held')"
)


async def _any_held(key: HeldKey, actor: str | None) -> bool:
    """Whether a write is held to `key` (`actor`'s only, when set), read with no lock. A
    hold answers only once it commits, so this sees every hold answered before the read;
    one held meanwhile may outlive the delete that reads none, as a `memory.set` sent
    meanwhile may, and with none the delete takes no lock."""
    return bool(await pg.fetchval(ANY_HELD, *key, actor))


async def held_to_forget(held: HeldForget | None) -> HeldForget | None:
    """`held` when a write is held to its key (`_any_held`, read before the commit), else
    None, so a delete with none takes no held write. A delete of the key as such reads
    `held.key`, whose user and sessions cover its head's; the head is named under its
    target, where every write is held, also when it is a derived shadow's row."""
    if held is None:
        return None
    org, namespace, _, user_id, _, memory_key = held.head
    key = held.key or HeldKey(org, namespace, memory_key, user_id, None)
    if not await _any_held(key, held.actor):
        return None
    return held


async def forget_in_commit(conn: Any, held: HeldForget | None, *, refuse: bool) -> None:
    """Supersede the held writes `held` names, if any, in a commit's transaction (`conn`,
    `pg_memory.commit_versions`), and with `refuse` refuse their text, as that commit
    refuses its own rows' values."""
    if held is None:
        return
    # SUPERSEDE_HELD first: a redaction of the head's key shares no earlier lock with a
    # commit of a derived shadow's row and takes the writes held to that key in one ordered
    # statement, as this one does. FORGET_HELD then finds none of them still held and takes
    # those held to the key under the user's other agents and sessions. Run first, it would
    # take some of the head's and leave the rest to a second statement, out of that order.
    gone = list(await conn.fetch(SUPERSEDE_HELD, *held.head, held.actor, held.kept))
    if held.key is not None:
        gone += await conn.fetch(FORGET_HELD, *held.key, held.actor)
    if refuse:
        await refusals.record_postgres(conn, refusals.held_text_rows(gone))


_HELD_KEYS = (
    "SELECT DISTINCT memory_key FROM loom.memory_held_writes WHERE org = $1 AND namespace = $2 "
    "AND memory_key = ANY($3::text[]) AND user_id = $4 AND session_id = $5 AND agent = $6 "
    "AND verdict = 'held'"
)


async def held_keys(
    identity: tuple[str, str, str, str, str], memory_keys: Sequence[str]
) -> set[str]:
    """Those of `memory_keys` a write is held to under `identity` (org, namespace, agent,
    user_id, session_id). A key Postgres cannot store has no held write, and the others are
    still read."""
    org, namespace, agent, user_id, session_id = identity
    if pg.unstorable(identity):
        return set()  # its commit refuses that text
    keys = [k for k in memory_keys if not pg.unstorable(k)]
    rows = await pg.fetch(_HELD_KEYS, org, namespace, keys, user_id, session_id, agent)
    return {str(r["memory_key"]) for r in rows}


_WRITES_HELD_TO = (
    "SELECT agent, user_id, session_id, memory_key, request->>'memory_type' AS memory_type, "
    "request->'value'->'steps' IS NOT NULL AS procedure, "
    "content_sha256 FROM loom.memory_held_writes WHERE org = $1 AND namespace = $2 "
    "AND memory_key = ANY($3::text[]) AND verdict = 'held' ORDER BY held_at, held_id"
)


async def writes_held_to(org: str, namespace: str, keys: Sequence[str]) -> list[dict[str, Any]]:
    """The identity, type and content hash of each write held to one of `keys` in the
    namespace, and whether its value is a procedure (a mapping with `steps`), oldest first:
    at most the namespace's bound of them."""
    if pg.unstorable((org, namespace)):
        return []
    rows = await pg.fetch(
        _WRITES_HELD_TO, org, namespace, [k for k in keys if not pg.unstorable(k)]
    )
    return [dict(r) for r in rows]


class HeldValue(NamedTuple):
    """A write held to a key, as a person erasure judges it: its id, identity and value as
    `memory.set` stores it (its JSON)."""

    held_id: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    value: str


# The writes held to the keys ($3) of the namespace ($2), under any identity.
_HELD_VALUES = (
    "SELECT h.held_id::text AS held_id, h.agent, h.user_id, h.session_id, h.memory_key, "
    "(h.request->'value')::text AS value FROM loom.memory_held_writes h WHERE h.org = $1 "
    "AND h.namespace = $2 AND h.memory_key = ANY($3::text[]) AND h.verdict = 'held' "
    "ORDER BY h.held_at, h.held_id"
)


async def held_values(org: str, namespace: str, keys: Sequence[str]) -> list[HeldValue]:
    """The writes held to `keys` in the namespace, under any identity, oldest first: at
    most the namespace's bound of them."""
    if pg.unstorable((org, namespace)):
        return []
    rows = await pg.fetch(_HELD_VALUES, org, namespace, [k for k in keys if not pg.unstorable(k)])
    return [
        HeldValue(
            r["held_id"], r["agent"], r["user_id"], r["session_id"], r["memory_key"], r["value"]
        )
        for r in rows
    ]


# A person erasure's (`erase`): the writes of the ids ($2) still held, locked in held order.
_ERASE_HELD = f"""
WITH o AS (SELECT h.org, h.held_id FROM loom.memory_held_writes h
  WHERE h.org = $1 AND h.held_id = ANY($2::uuid[]) AND h.verdict = 'held'
  {_HELD_ORDER} FOR UPDATE OF h)
DELETE FROM loom.memory_held_writes h USING o WHERE (h.org, h.held_id) = (o.org, o.held_id)
RETURNING h.held_id
"""


# The scopes of the writes `erase` deletes: a held write never changes its own.
_HELD_SCOPES = """
SELECT DISTINCT org, namespace, user_id FROM loom.memory_held_writes
WHERE org = $1 AND held_id = ANY($2::uuid[]) AND verdict = 'held'
"""


async def erase(org: str, held_ids: Sequence[str]) -> int:
    """Delete the writes of `held_ids` still held, which a person erasure judged to quote
    the person (`derived_erasure.erase_held`), under their users' admission locks, taken
    as a forget takes them: a commit that admits or carries one of them holds its user's
    lock until it ends, and locks the key's held writes in its own order, so the delete
    waits for it before it locks any. Answers how many."""
    ids = [uuid.UUID(i) for i in held_ids]
    scopes = await pg.fetch(_HELD_SCOPES, org, ids)
    if not scopes:
        return 0
    async with pg.transaction() as conn:
        await refusals.lock_postgres(conn, [dict(s) for s in scopes], forgetting=True)
        with governance_journal.not_journalled("held_admission.drop"):
            gone = await conn.fetch(_ERASE_HELD, org, ids)
    return len(gone)


async def forget(key: HeldKey, *, actor: str | None = None) -> int:
    """Supersede the key's held writes `FORGET_HELD` picks (`actor`: only its writes),
    clear their requests and refuse their text as a committed row's: what `memory.delete`
    of a key with no head asks of the writes held before it. Answers how many."""
    if pg.unstorable((*key, actor)) or not await _any_held(key, actor):
        return 0
    async with pg.transaction() as conn:
        # The user's admission lock, as a commit that forgets held writes takes it: every
        # hold answered before the delete is seen, and the refusal is in before a write
        # checks it.
        scope = {"org": key.org, "namespace": key.namespace, "user_id": key.user_id}
        await refusals.lock_postgres(conn, [scope], forgetting=True)
        gone = await conn.fetch(FORGET_HELD, *key, actor)
        await refusals.record_postgres(conn, refusals.held_text_rows(gone))
    return len(gone)


# The lock modes that refuse a delete, as SQL literals.
_NO_DELETE = ", ".join(f"'{mode}'" for mode, what in sorted(REFUSES.items()) if "delete" in what)

# The held write `h`'s key has a live head with a lock in force
# (`server.memory.domain.lock.effective_mode`), which a clear leaves, at $10: the second the
# clear weighs locks at (`clear`'s `locks_at`).
_LOCKED_HEAD = (
    "SELECT 1 FROM loom.memory_current c WHERE (c.org, c.namespace, c.agent, c.user_id, "
    "c.session_id, c.memory_key) = (h.org, h.namespace, h.agent, h.user_id, h.session_id, "
    "h.memory_key) AND c.row->>'tombstoned_at' IS NULL "
    f"AND c.row->>'lock_mode' IN ({_NO_DELETE}) AND (c.row->>'lock_until' IS NULL "
    "OR (c.row->>'lock_until')::timestamp > $10::timestamp)"
)


async def clear(
    org: str,
    namespace: str,
    user_id: str | None,
    agent: str | None,
    before: datetime | None = None,
    *,
    rule: Protection,
    locks_at: datetime | None = None,
) -> tuple[datetime | None, datetime]:
    """Supersede and refuse the text of the writes held before `before` in `namespace` under
    `user_id` and of `agent` (None: any), as `memory.clear` of that scope asks, but those
    held to a key whose head has a lock in force at `locks_at`'s second, or that `rule`, the
    protection the namespace's rule gives the call (`protection_gate.of`), keeps from it:
    the clear leaves those heads. A `locks_at` of None is this replica's time once the
    clear holds its users' admission locks, which their holds wait for. Returns the bound
    and that time, which `memory.clear` records for `loom reconcile` to make the clear
    again with: the bound is `before`, else Postgres's time once the holds in flight in the
    namespace have ended (`_holds_ended`), and None for a scope Postgres cannot store, where
    nothing is held."""
    if pg.unstorable((org, namespace, user_id or "", agent or "")):
        return None, locks_at or naive_utc_now()
    at = as_aware_utc(before) if before else await _holds_ended(org, namespace)
    async with pg.transaction() as conn:
        users = await conn.fetch(_CLEARED_USERS, org, namespace, user_id, agent, at)
        if users:
            # Each user's admission lock, as a forget takes it: the refusal is in before a
            # write of that user checks it.
            scopes = [{"org": org, "namespace": namespace, "user_id": r["user_id"]} for r in users]
            await refusals.lock_postgres(conn, scopes, forgetting=True)
        locks_at = locks_at or naive_utc_now()
        if not users:
            return at, locks_at
        cleared = [r["user_id"] for r in users]
        kept = await _protected_heads(conn, org, namespace, cleared, agent, at) if rule else []
        # The agent, user, session and memory key of each head the clear leaves.
        left = [[k[i] for k in kept] for i in range(2, 6)]
        second = to_naive_utc_second(locks_at)
        gone = await conn.fetch(_CLEAR_HELD, org, namespace, cleared, agent, at, *left, second)
        await refusals.record_postgres(conn, refusals.held_text_rows(gone))
    return at, locks_at


async def _holds_ended(org: str, namespace: str) -> datetime:
    """Postgres's time once every hold in `namespace` that took the namespace's generation
    row before it has ended. A hold keeps that row shared until it ends and stamps
    `held_at` after it takes it, so each write held before this time is committed when the
    clear reads, as its replay by `loom reconcile` reads it. The row is taken in a
    transaction of its own, which ends before the clear takes its users' locks: a hold takes
    its user's lock before the row."""
    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        # As a hold creates it, so a first hold in flight is waited for too.
        await conn.execute(
            "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, 0) "
            "ON CONFLICT (org, scope) DO NOTHING",
            org,
            namespace,
        )
        await conn.execute(
            "SELECT 1 FROM loom.scope_generations WHERE org = $1 AND scope = $2 FOR UPDATE",
            org,
            namespace,
        )
        ended: datetime = await conn.fetchval("SELECT clock_timestamp()")
        return ended


async def _protected_heads(
    conn: asyncpg.Connection,
    org: str,
    namespace: str,
    user_ids: list[str],
    agent: str | None,
    at: datetime,
) -> list[IdentityKey]:
    """The keys of the writes a clear supersedes whose live head is protected
    (`protection.is_protected`), read under the clear's admission locks of their users,
    which a hold takes too: no write of theirs is held to another key meanwhile."""
    from server.memory.store.pg_memory import HEAD_COLUMNS, decode_head  # it imports this module

    heads = await conn.fetch(
        f"SELECT {HEAD_COLUMNS} FROM loom.memory_current c WHERE {_HELD_HEAD}",
        org,
        namespace,
        user_ids,
        agent,
        at,
    )
    return [
        identity_key(h)
        for h in (_hydrate(decode_head(r)) for r in heads)
        if protection.is_protected(h)
    ]


# Held before $5.
_CLEARED = (
    "h.org = $1 AND h.namespace = $2 AND h.verdict = 'held' "
    "AND h.held_at < $5::timestamptz AND ($4::text IS NULL OR h.agent = $4)"
)
# The users of the writes a clear of user $3 (NULL: every user) supersedes.
_CLEARED_USERS = (
    "SELECT DISTINCT h.user_id FROM loom.memory_held_writes h "
    f"WHERE {_CLEARED} AND ($3::text IS NULL OR h.user_id = $3)"
)
# The live head of each key a write the clear supersedes is held to.
_HELD_HEAD = (
    "c.row->>'tombstoned_at' IS NULL AND (c.org, c.namespace, c.agent, c.user_id, "
    "c.session_id, c.memory_key) IN (SELECT h.org, h.namespace, h.agent, h.user_id, "
    f"h.session_id, h.memory_key FROM loom.memory_held_writes h WHERE {_CLEARED} "
    "AND h.user_id = ANY($3::text[]))"
)
# Those held to a key ($6-$9: its agent, user, session and memory key) the clear leaves.
_CLEAR_HELD = f"""
WITH o AS ({_HELD}
  WHERE {_CLEARED} AND h.user_id = ANY($3::text[]) AND NOT EXISTS ({_LOCKED_HEAD})
  AND (h.agent, h.user_id, h.session_id, h.memory_key) NOT IN (
    SELECT * FROM unnest($6::text[], $7::text[], $8::text[], $9::text[]))
  {_HELD_ORDER} FOR UPDATE OF h)
UPDATE loom.memory_held_writes h SET verdict = 'superseded', verdict_at = clock_timestamp(),
  detail = 'cleared', request = '{{}}', principal = '{{}}', actor = '', label = NULL
FROM o WHERE (h.org, h.held_id) = (o.org, o.held_id)
RETURNING o.org, o.namespace, o.agent, o.user_id, o.session_id, o.memory_key, o.v
"""


# The writes held in (org, namespace) that wait for their verdict, to the keys $3 (NULL: any
# key).
_UNDECIDED = (
    "FROM loom.memory_held_writes WHERE org = $1 AND namespace = $2 AND verdict = 'held' "
    "AND ($3::text[] IS NULL OR memory_key = ANY($3::text[]))"
)


def _held_to(memory_keys: Sequence[str] | None) -> list[str] | None:
    """`memory_keys` as `_UNDECIDED`'s $3: None for any key, and no key Postgres cannot
    store, which has no write held to it."""
    return [k for k in memory_keys if not pg.unstorable(k)] if memory_keys else None


async def undecided(org: str, namespace: str, memory_keys: Sequence[str] | None = None) -> int:
    """How many writes held in (org, namespace), to `memory_keys` (None or empty: any key),
    wait for their verdict."""
    if pg.unstorable((org, namespace)):
        return 0
    sql = f"SELECT count(*) {_UNDECIDED}"
    return int(await pg.fetchval(sql, org, namespace, _held_to(memory_keys)))


async def undecided_keys(
    org: str, namespace: str, memory_keys: Sequence[str] | None, limit: int
) -> list[str]:
    """The first `limit` keys, in order, of the writes `undecided` counts."""
    if pg.unstorable((org, namespace)):
        return []
    sql = f"SELECT DISTINCT memory_key {_UNDECIDED} ORDER BY memory_key LIMIT $4"
    rows = await pg.fetch(sql, org, namespace, _held_to(memory_keys), limit)
    return [r["memory_key"] for r in rows]


async def status(org: str, held_id: str) -> dict[str, Any] | None:
    """The held write `held_id` of `org` and its verdict, without its request; None for
    an id that names none."""
    try:
        hid = uuid.UUID(held_id)
    except ValueError:
        return None
    if pg.unstorable(org):
        return None
    row = await pg.fetchrow(
        "SELECT held_id::text AS held_id, namespace, user_id, session_id, memory_key, "
        "operation, content_sha256, reason, held_at, verdict, verdict_at, revision, detail "
        "FROM loom.memory_held_writes WHERE org = $1 AND held_id = $2",
        org,
        hid,
    )
    return None if row is None else dict(row)


async def sealed_signings(page: int, limit: int | None = None) -> AsyncIterator[asyncpg.Record]:
    """The undecided held writes' sealed signing key identities (`sealed`), with their `org`
    and `held_id`, in key order: read `page` rows at a time, at most `limit` of them."""
    after = ("", uuid.UUID(int=0))
    left = limit
    while left is None or left > 0:
        size = page if left is None else min(page, left)
        rows = await pg.fetch(
            "SELECT org, held_id, principal->>'signing_authority' AS sealed "
            "FROM loom.memory_held_writes WHERE (org, held_id) > ($1, $2) "
            "AND verdict = 'held' AND jsonb_typeof(principal->'signing_authority') = 'string' "
            "ORDER BY org, held_id LIMIT $3",
            *after,
            size,
        )
        for r in rows:
            yield r
        if len(rows) < size:
            return
        if left is not None:
            left -= size
        after = (rows[-1]["org"], rows[-1]["held_id"])


async def reseal_signing(*, dry_run: bool, page: int) -> tuple[int, list[str]]:
    """Seal again under the sealing root the signing key identity the undecided writes'
    claims keep, so a rotation that drops a root leaves them checkable: how many it wrote
    again (with `dry_run`, how many open only under another root), and the `org/held_id` of
    those no root opens. The rows are read `page` at a time in key order, and each is
    written alone, only while it still holds the value read, so no lock outlives its
    statement."""
    count = 0
    lost: list[str] = []
    async for r in sealed_signings(page):
        new = resealed(SIGNING_PURPOSE, r["sealed"])
        if new is None:
            if not unseal(SIGNING_PURPOSE, r["sealed"], warn=False):
                lost.append(f"{r['org']}/{r['held_id']}")
            continue
        if dry_run:
            count += 1
            continue
        done = await pg.execute_in_transaction(
            "UPDATE loom.memory_held_writes SET principal = "
            "jsonb_set(principal, '{signing_authority}', to_jsonb($4::text)) "
            "WHERE org = $1 AND held_id = $2 AND verdict = 'held' "
            "AND principal->>'signing_authority' = $3",
            r["org"],
            r["held_id"],
            r["sealed"],
            new,
        )
        if done == "UPDATE 1":
            count += 1
    return count, lost


async def newest_held(key: HeldKey) -> dict[str, Any] | None:
    """The newest write to `key` still held under its user, any agent's, or None: the last
    in the order the admission takes them, by `held_at`, then `held_id`."""
    if pg.unstorable(key):
        return None
    # The session as a condition of its own, not a parameter that may be NULL, so the plan
    # of a prepared statement reads the session's writes from the index, newest first.
    in_session = "" if key.session_id is None else "AND h.session_id = $5 "
    row = await pg.fetchrow(
        "SELECT h.held_id::text AS held_id, h.held_at, h.content_sha256, h.operation "
        "FROM loom.memory_held_writes h WHERE h.org = $1 AND h.namespace = $2 "
        f"AND h.memory_key = $3 AND h.user_id = $4 {in_session}AND h.verdict = 'held' "
        # The table's `held_id`: the bare name would be the text the statement selects.
        "ORDER BY h.held_at DESC, h.held_id DESC LIMIT 1",
        *(key if in_session else key[:4]),
    )
    return None if row is None else dict(row)


def _json(value: Mapping[str, Any]) -> Any:
    """Through JSON once, so the pool's codec (plain `json.dumps`) can store it: a value
    JSON has no type for (a datetime) becomes its text, and an `IntEnum` such as `Role`
    its number."""
    return json.loads(json.dumps(value, default=str))
