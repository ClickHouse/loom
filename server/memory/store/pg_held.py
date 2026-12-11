"""Held writes under the Postgres authority (`loom.memory_held_writes`).

A `memory.set` or `memory.update_by_id` whose embedding failed, or a `memory.set` whose
admission check kept moving past `pg_admission_deadline_ms`, is stored here instead of
answering 503: not a revision, with no delivery, so no publisher sends it and no read
serves its value. `hold` stores one under the same scope locks a commit takes, so an
erasure of its scope either deletes it or runs after it; its answer is the idempotency
key's in the same transaction, so a retry replays it. A verdict later replaces `held`,
and the request is cleared then (docs/architecture/storage-authority.md#held-writes).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import asyncpg

from server.core import idempotency, pg
from server.core.secrets_at_rest import resealed, unseal
from server.memory.domain.lock import REFUSES
from server.memory.store import pg_memory, refusals
from server.memory.store.pg_memory import IdempotencyFenced
from server.memory.store.rows import IdentityKey
from server.settings import settings

# The advisory lock of an org's holds (`$1`, the org): they take turns under it to count the
# bounds and store.
_HOLD_LOCK = "hashtextextended('loom.held/' || $1::text, 0)"


class _NoTurn(Exception):
    """The org's hold lock not taken within the lock timeout or the statement timeout,
    whichever ends the wait first."""


_KEY_COLUMNS = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
_KEY = (
    "org = $1 AND namespace = $2 AND agent = $3 AND user_id = $4 AND session_id = $5 "
    "AND memory_key = $6"
)


# The purpose a held write's signing key identity is sealed for.
SIGNING_PURPOSE = "held-write-signing-key"


@dataclass(frozen=True)
class HeldWrite:
    """A write to hold: its key, the op and its validated input, the writer's claims and
    the provenance its commit stamps, the hash of its value and why it is held."""

    key: IdentityKey
    operation: str
    request: Mapping[str, Any]
    principal: Mapping[str, Any]
    actor: str
    source_class: str
    content_sha256: str
    reason: str
    # The head version the write read, for a revision of it (memory.update_by_id): held only
    # while that head is the key's, as its commit would check.
    over_version: int | None = None
    # The id of the token that wrote it (`AuthInfo.token_id`), '' for none.
    token_id: str = ""


async def hold(write: HeldWrite, answer: Mapping[str, Any]) -> str | None:
    """Store `write` and, when the request claimed an idempotency key, `answer` as that
    key's answer, returning its held id. None, with nothing stored, for a write that is
    not held (docs/architecture/storage-authority.md#held-writes). Raises the refusal a
    commit of it would raise, and IdempotencyFenced when a retry took the key over."""
    if pg.unstorable(
        [*write.key, write.actor, write.token_id, dict(write.request), dict(write.principal)]
    ):
        return None  # text Postgres cannot store: the commit refuses it too
    if write.key[1] in pg_memory.POLICY_SCOPE_NAMES:
        return None  # the org's policy scope, which holds no memory: the commit refuses it
    org, namespace, agent, user_id, session_id, memory_key = write.key
    held_id = str(uuid.uuid4())
    try:
        async with pg.transaction() as conn:
            await pg.bound_lock_waits(conn)
            # The org's holds take turns; taken before any other lock, so a waiting hold
            # blocks no commit, erasure or redaction.
            try:
                await conn.execute(f"SELECT pg_advisory_xact_lock({_HOLD_LOCK})", org)
            except (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError):
                raise _NoTurn from None
            # The scope's admission locks, which an erasure of it holds alone while it runs
            # (a hold then raises RefusalLocked at once, as the commit does), then the
            # namespace's generation, which a redaction updates: neither runs beside a hold,
            # so each deletes or refuses the held writes stored before it.
            await refusals.lock_postgres(
                conn, [{"org": org, "namespace": namespace, "user_id": user_id}]
            )
            # Text an erasure refused, or a scope an unfinished erasure may reach, refuses
            # the hold as it would the commit. Like the commit's, these reads need only the
            # locks above, not the generation row, so the namespace's commits do not wait on
            # them.
            policy_row = dict(zip(_KEY_COLUMNS, write.key, strict=True))
            value = write.request.get("value")
            await refusals.check_postgres(conn, [refusals.content_policy_row(policy_row, value)])
            counts = await conn.fetchrow(
                "SELECT (SELECT count(*) FROM (SELECT 1 FROM loom.memory_held_writes "
                "  WHERE org = $1 AND namespace = $2 AND verdict = 'held' LIMIT $3) n) AS ns, "
                "(SELECT count(*) FROM (SELECT 1 FROM loom.memory_held_writes "
                "  WHERE org = $1 AND verdict = 'held' LIMIT $4) o) AS org",
                org,
                namespace,
                settings.pg_held_writes_per_namespace,
                settings.pg_held_writes_per_org,
            )
            if (
                counts["ns"] >= settings.pg_held_writes_per_namespace
                or counts["org"] >= settings.pg_held_writes_per_org
            ):
                return None
            # Made at 0 where the namespace has none yet (a missing row reads as 0), so a
            # hold also waits for a first commit in flight there, whose head becomes its
            # base.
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
            base = await conn.fetchrow(
                f"SELECT seq, memory_id, version FROM loom.memory_current WHERE {_KEY}",
                *write.key,
            )
            if write.over_version is not None and (
                base is None or int(base["version"]) != write.over_version
            ):
                return None
            await conn.execute(
                "INSERT INTO loom.memory_held_writes (org, held_id, namespace, agent, user_id, "
                "session_id, memory_key, operation, request, principal, actor, source_class, "
                "content_sha256, base_seq, memory_id, reason, token_id) VALUES ($1, $2, $3, $4, "
                "$5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)",
                org,
                uuid.UUID(held_id),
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
                write.token_id,
            )
            claim = idempotency.claim_of(write.operation)
            if claim is not None:
                stored = await conn.fetchval(
                    "UPDATE loom.idempotency SET state = 'done', status_code = 200, "
                    "response_body = $4, response_headers = '{}', lease_until = NULL "
                    "WHERE org = $1 AND key_hash = $2 AND lease_token = $3 AND state = 'running' "
                    "RETURNING 1",
                    *claim,
                    _json({**answer, "held_id": held_id}),
                )
                if stored is None:
                    raise IdempotencyFenced()
    except _NoTurn:
        return None
    return held_id


_ANY_HELD = (
    "SELECT EXISTS (SELECT 1 FROM loom.memory_held_writes WHERE org = $1 AND namespace = $2 "
    "AND memory_key = $3 AND user_id = $4 AND ($5::text IS NULL OR session_id = $5) "
    "AND ($6::text IS NULL OR actor = $6) AND verdict = 'held')"
)


async def forget(
    org: str,
    namespace: str,
    user_id: str,
    session_id: str | None,
    memory_key: str,
    *,
    actor: str | None = None,
) -> None:
    """Supersede the key's writes held under `user_id` and `session_id` (None: every
    session), by any agent but one holding over its own live head, and only `actor`'s when
    it is set (a code namespace's member deletes only what it wrote), and clear their
    requests: what `memory.delete` of a key it found no head of asks of the writes held
    before it."""
    if pg.unstorable((org, namespace, user_id, session_id or "", memory_key, actor or "")):
        return
    # A hold answers only once it commits, so this read sees every hold answered before the
    # delete; with none, the delete takes no lock.
    if not await pg.fetchval(_ANY_HELD, org, namespace, memory_key, user_id, session_id, actor):
        return
    async with pg.transaction() as conn:
        # The user's admission lock, as a forgetting commit takes it: every hold answered
        # before the delete is seen, and the refusal is in before a write checks it.
        scope = {"org": org, "namespace": namespace, "user_id": user_id}
        await refusals.lock_postgres(conn, [scope], forgetting=True)
        gone = await conn.fetch(
            pg_memory.FORGET_HELD, org, namespace, memory_key, user_id, session_id, actor
        )
        await refusals.record_postgres(conn, refusals.held_text_rows(gone))


# The lock modes that refuse a delete, as SQL literals.
_NO_DELETE = ", ".join(f"'{mode}'" for mode, what in sorted(REFUSES.items()) if "delete" in what)

# The held write `h`'s key has a live head with a lock in force
# (`server.memory.domain.lock.effective_mode`), which a clear leaves.
_LOCKED_HEAD = (
    "SELECT 1 FROM loom.memory_current c WHERE (c.org, c.namespace, c.agent, c.user_id, "
    "c.session_id, c.memory_key) = (h.org, h.namespace, h.agent, h.user_id, h.session_id, "
    "h.memory_key) AND c.row->>'tombstoned_at' IS NULL "
    f"AND c.row->>'lock_mode' IN ({_NO_DELETE}) AND (c.row->>'lock_until' IS NULL "
    "OR (c.row->>'lock_until')::timestamp > (now() AT TIME ZONE 'UTC'))"
)


async def clear(org: str, namespace: str, user_id: str | None, agent: str | None) -> int:
    """Supersede the writes held in `namespace` under `user_id` and of `agent` (None:
    any) before now, and clear their requests: what `memory.clear` of that scope asks of
    the writes held before it, a key with no head included. A write held to a key whose
    head has a lock in force stays, as the clear leaves that head and the write would have
    survived it committed; a lock added between this statement and the clear's page of
    that key loses the write. Their text is refused, as the clear refuses its tombstones',
    under each of their users' admission locks, which keep that user's commits out; a write
    held while the clear runs may survive it, as a `memory.set` sent meanwhile may. The
    number superseded."""
    if pg.unstorable((org, namespace, user_id or "", agent or "")):
        return 0
    async with pg.transaction() as conn:
        users = await conn.fetch(_CLEARED_USERS, org, namespace, user_id, agent)
        if not users:
            return 0
        # Each user's admission lock, as a forget takes it: the refusal is in before a write
        # of that user checks it.
        scopes = [{"org": org, "namespace": namespace, "user_id": r["user_id"]} for r in users]
        await refusals.lock_postgres(conn, scopes, forgetting=True)
        gone = await conn.fetch(_CLEAR_HELD, org, namespace, [r["user_id"] for r in users], agent)
        await refusals.record_postgres(conn, refusals.held_text_rows(gone))
    return len(gone)


_CLEARED = (
    "h.org = $1 AND h.namespace = $2 AND h.verdict = 'held' AND h.held_at < now() "
    "AND ($4::text IS NULL OR h.agent = $4)"
)
# The users of the writes a clear of user $3 (NULL: every user) supersedes.
_CLEARED_USERS = (
    "SELECT DISTINCT h.user_id FROM loom.memory_held_writes h "
    f"WHERE {_CLEARED} AND ($3::text IS NULL OR h.user_id = $3)"
)
_CLEAR_HELD = f"""
WITH o AS ({pg_memory.HELD_ROWS}
  WHERE {_CLEARED} AND h.user_id = ANY($3::text[]) AND NOT EXISTS ({_LOCKED_HEAD})
  {pg_memory.HELD_ORDER} FOR UPDATE OF h)
UPDATE loom.memory_held_writes h SET verdict = 'superseded', verdict_at = now(),
  detail = 'cleared', request = '{{}}', principal = '{{}}'
FROM o WHERE (h.org, h.held_id) = (o.org, o.held_id)
RETURNING o.org, o.namespace, o.agent, o.user_id, o.session_id, o.memory_key, o.v
"""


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
        "SELECT held_id::text AS held_id, namespace, agent, user_id, session_id, memory_key, "
        "operation, content_sha256, reason, held_at, verdict, verdict_at, revision, detail, "
        "token_id "
        "FROM loom.memory_held_writes WHERE org = $1 AND held_id = $2",
        org,
        hid,
    )
    return None if row is None else dict(row)


async def reseal_signing(*, dry_run: bool) -> tuple[int, list[str]]:
    """Seal again under the root secret the signing key identity the undecided writes'
    claims keep, so a rotation that drops the previous root leaves them checkable: how
    many it wrote again (with `dry_run`, how many opened only with the previous root),
    and the `org/held_id` of those neither root opens. Each row is written alone, only
    while it still holds the value read, so no lock outlives its statement."""
    rows = await pg.fetch(
        "SELECT org, held_id, principal->>'signing_authority' AS sealed "
        "FROM loom.memory_held_writes WHERE verdict = 'held' "
        "AND jsonb_typeof(principal->'signing_authority') = 'string'"
    )
    count = 0
    lost: list[str] = []
    for r in rows:
        new = resealed(SIGNING_PURPOSE, r["sealed"])
        if new is None:
            if not unseal(SIGNING_PURPOSE, r["sealed"], warn=False):
                lost.append(f"{r['org']}/{r['held_id']}")
            continue
        if dry_run:
            count += 1
            continue
        done = await pg.execute(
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


async def newest_held(
    org: str, namespace: str, user_id: str, session_id: str, memory_key: str
) -> dict[str, Any] | None:
    """The newest write to the key still held under `user_id` and `session_id`, any
    agent's, or None."""
    if pg.unstorable((org, namespace, user_id, session_id, memory_key)):
        return None
    row = await pg.fetchrow(
        "SELECT held_id::text AS held_id, held_at, content_sha256, operation "
        "FROM loom.memory_held_writes WHERE org = $1 AND namespace = $2 AND user_id = $3 "
        "AND session_id = $4 AND memory_key = $5 AND verdict = 'held' "
        "ORDER BY held_at DESC LIMIT 1",
        org,
        namespace,
        user_id,
        session_id,
        memory_key,
    )
    return None if row is None else dict(row)


def _json(value: Mapping[str, Any]) -> Any:
    """Through JSON once: a datetime or an enum in the value becomes its text."""
    return json.loads(json.dumps(value, default=str))
