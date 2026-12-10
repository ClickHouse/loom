"""The admission of held writes (`loom.memory_held_writes`) under the Postgres authority.

A worker leases a batch of a namespace's held writes (`lease_batch`) and admits them in
lease order, by when each could next be leased: `prejudge` reads, under the hold's locks,
what decides each before the write path runs (`server.memory.domain.held_admission`); the
write path then runs with the write's `Ticket` bound (`admitting`), and the first commit it
makes to the held write's key judges it again in its own transaction and records the verdict
there (`record_in_commit`), so a head never moves without its verdict and the lease fences a
worker that lost it. Its other commits (a peer's conflict mark, a refined row's retirement)
are the write path's own. A verdict reached without a commit is recorded by `settle`
(docs/architecture/storage-authority.md#held-writes)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import org_registry, pg
from server.memory.domain import held_admission
from server.memory.store import refusals
from server.memory.store.rows import IdentityKey, identity_key
from server.settings import settings


@dataclass(frozen=True)
class Ticket:
    """A leased held write, as the admission read it."""

    org: str
    held_id: str
    key: IdentityKey
    operation: str
    request: Mapping[str, Any]
    principal: Mapping[str, Any]
    memory_id: str | None
    held_at: datetime
    lease_token: int


class HeldLost(Exception):
    """The held write was decided, removed or its lease taken since it was leased: this
    admission records nothing."""


class HeldNotAdmitted(Exception):
    """The commit found what keeps the held write from being admitted; nothing of the
    commit stands, and the verdict is `settle`'s."""

    def __init__(self, outcome: held_admission.Outcome) -> None:
        super().__init__(outcome)
        self.outcome = outcome


@dataclass
class _Admission:
    ticket: Ticket
    # Set by the commit that records the verdict, and when the replay ends: a later commit
    # of the replay, or of a task it started, is not the held write's.
    recorded: bool = False
    ended: bool = False
    # The memory a merge of the replay reinforces once its verdict is recorded.
    reinforce: str | None = None


_admitting: ContextVar[_Admission | None] = ContextVar("loom_held_admitting", default=None)


@contextmanager
def admitting(ticket: Ticket) -> Iterator[None]:
    """Run the write path for `ticket`: its first commit to the key judges and records it."""
    admission = _Admission(ticket)
    token = _admitting.set(admission)
    try:
        yield
    finally:
        admission.ended = True
        _admitting.reset(token)


def unrecorded_ticket() -> Ticket | None:
    """The held write the write path is admitting and no commit has recorded yet, if any."""
    admission = _admitting.get()
    if admission is None or admission.recorded or admission.ended:
        return None
    return admission.ticket


def recorded() -> bool:
    """Whether a commit of this replay recorded the held write's verdict."""
    admission = _admitting.get()
    return admission is not None and admission.recorded


def owe_reinforcement(memory_id: str) -> None:
    """A merge of this replay reinforces `memory_id`: the admission does so once it has
    recorded the verdict, so a pass that ends before then reinforces nothing twice."""
    admission = _admitting.get()
    if admission is not None:
        admission.reinforce = memory_id


def owed_reinforcement() -> str | None:
    """The memory a merge of this replay owes a reinforcement, if any."""
    admission = _admitting.get()
    return None if admission is None else admission.reinforce


def committed_verdict() -> None:
    """A commit of this replay that recorded the held write's verdict has landed."""
    admission = _admitting.get()
    if admission is not None:
        admission.recorded = True


_COLUMNS = (
    "org, held_id::text AS held_id, namespace, agent, user_id, session_id, memory_key, "
    "operation, request, principal, memory_id::text AS memory_id, held_at, "
    "lease_token"
)


def _ticket(row: Mapping[str, Any]) -> Ticket:
    return Ticket(
        org=row["org"],
        held_id=row["held_id"],
        key=(
            row["org"],
            row["namespace"],
            row["agent"],
            row["user_id"],
            row["session_id"],
            row["memory_key"],
        ),
        operation=row["operation"],
        request=row["request"],
        principal=row["principal"],
        memory_id=row["memory_id"],
        held_at=row["held_at"],
        lease_token=int(row["lease_token"]),
    )


async def lease_batch(limit: int, lease_s: float, *, refused: Sequence[str]) -> list[Ticket]:
    """Lease, for `lease_s` seconds, up to `limit` held writes of one namespace, taking
    writes and namespaces by when each write could next be leased (when it was held, or
    when its last lease ended), and return them in that order; none while every waiting
    write is leased. So writes deferred again and again wait their turn behind the others,
    in their namespace and across namespaces, and a write that runs out of time at every
    pass does not hold back the other keys. A namespace with a write still leased is
    passed over, so a backlog left waiting in one namespace does not hold back the others'
    writes. Two passes that start together may still lease writes of one namespace, each
    its own rows: a write's admission waits for its key's older ones (`older_waiting`),
    whichever pass holds them. The writes of the `refused` orgs and of deleted ones
    (`org_registry.work_refused`) wait in place."""
    async with pg.transaction() as conn:
        first = await conn.fetchrow(
            "SELECT org, namespace FROM loom.memory_held_writes h WHERE verdict = 'held' "
            f"AND {org_registry.pg_refused_sql('h.org', 1)} "
            "AND (lease_until IS NULL OR lease_until < clock_timestamp()) "
            # A write is leased when its due time is ahead (one held since this transaction
            # began looks so too, and waits a pass): the probe reads only the writes due
            # from now, a range of a due-time index, never every write waiting.
            "AND NOT EXISTS (SELECT 1 FROM loom.memory_held_writes l "
            "  WHERE (l.org, l.namespace) = (h.org, h.namespace) AND l.verdict = 'held' "
            "  AND coalesce(l.lease_until, l.held_at) >= now()) "
            "ORDER BY coalesce(lease_until, held_at), held_at LIMIT 1 FOR UPDATE SKIP LOCKED",
            list(refused),
        )
        if first is None:
            return []
        rows = await conn.fetch(
            "UPDATE loom.memory_held_writes h SET lease_token = h.lease_token + 1, "
            "lease_until = clock_timestamp() + make_interval(secs => $3) "
            "FROM (SELECT org AS f_org, held_id AS f_id, "
            "  coalesce(lease_until, held_at) AS f_due FROM loom.memory_held_writes "
            "  WHERE org = $1 AND namespace = $2 AND verdict = 'held' "
            "  AND (lease_until IS NULL OR lease_until < clock_timestamp()) "
            "  ORDER BY coalesce(lease_until, held_at), held_at LIMIT $4 "
            "  FOR UPDATE SKIP LOCKED) f "
            f"WHERE (h.org, h.held_id) = (f.f_org, f.f_id) RETURNING {_COLUMNS}, f.f_due",
            first["org"],
            first["namespace"],
            float(lease_s),
            int(limit),
        )
    rows = sorted(rows, key=lambda r: (r["f_due"], r["held_at"]))
    return [_ticket(r) for r in rows]


async def backlog(refused: Sequence[str]) -> tuple[int, int, int]:
    """The undecided held writes a pass may take, the seconds the oldest of them has waited,
    and the undecided writes of the orgs that are not active (`refused` and the deleted
    ones), which no pass takes until they are."""
    row = await pg.fetchrow(
        "SELECT count(*) FILTER (WHERE takes) AS n, coalesce(extract(epoch FROM "
        "clock_timestamp() - min(held_at) FILTER (WHERE takes)), 0) AS oldest, "
        "count(*) FILTER (WHERE NOT takes) AS inactive FROM (SELECT held_at, "
        f"{org_registry.pg_refused_sql('h.org', 1)} AS takes "
        "FROM loom.memory_held_writes h WHERE verdict = 'held') w",
        list(refused),
    )
    return (int(row["n"]), int(row["oldest"]), int(row["inactive"])) if row else (0, 0, 0)


RELEASE = """
WITH r AS (SELECT h.org, h.held_id FROM loom.memory_held_writes h
  JOIN unnest($2::uuid[], $3::bigint[]) AS t(held_id, lease_token)
    ON h.held_id = t.held_id AND h.lease_token = t.lease_token
  WHERE h.org = $1 AND h.verdict = 'held' FOR UPDATE OF h SKIP LOCKED)
UPDATE loom.memory_held_writes h SET lease_until = now()
FROM r WHERE (h.org, h.held_id) = (r.org, r.held_id)
"""


async def release(tickets: list[Ticket]) -> None:
    """End the leases of `tickets`, writes a pass leased but did not start, so a pass may
    take them again once no other write of their namespace is leased (one the batch started
    and left held keeps its lease), behind the writes waiting longer and in the order they
    were held: they share one release time. It takes no earlier lock, so it skips a row
    another statement has locked rather than wait for it: that write keeps its lease until
    it ends."""
    await pg.execute(
        RELEASE,
        tickets[0].org,
        [uuid.UUID(t.held_id) for t in tickets],
        [t.lease_token for t in tickets],
    )


async def _locked(conn: Any, t: Ticket) -> int | None:
    """Lock `t`'s row, still held and leased to this admission, and read its base, which
    an older write's admission may have moved since the lease; None when it is not."""
    base = await conn.fetchval(
        "SELECT base_seq FROM loom.memory_held_writes WHERE org = $1 AND held_id = $2 "
        "AND verdict = 'held' AND lease_token = $3 AND lease_until > clock_timestamp() "
        "FOR UPDATE",
        t.org,
        uuid.UUID(t.held_id),
        t.lease_token,
    )
    return None if base is None else int(base)


async def _hold_locks(conn: Any, t: Ticket) -> bool:
    """The locks a hold takes: the scope's admission locks, then the namespace's
    generation row, so no erasure or redaction of the scope runs beside the judgement.
    False while an erasure holds the scope (`refusals.RefusalLocked`): it runs, so the
    write waits, as `held_admission.erasure_outcome` has it."""
    org, namespace, _, user_id, _, _ = t.key
    try:
        await refusals.lock_postgres(
            conn, [{"org": org, "namespace": namespace, "user_id": user_id}]
        )
    except refusals.RefusalLocked:
        return False
    await conn.execute(
        "SELECT 1 FROM loom.scope_generations WHERE org = $1 AND scope = $2 FOR SHARE",
        org,
        namespace,
    )
    return True


async def _judgement(
    conn: Any, t: Ticket, base: int
) -> tuple[held_admission.Outcome | None, list[held_admission.Erasure]]:
    """What decides `t`, over the head `base`, read under the hold's locks, and the
    erasures that drop `t` when one does."""
    org, namespace, _, user_id, _, _ = t.key
    facts = await conn.fetchrow(
        "SELECT EXISTS (SELECT 1 FROM loom.erased_memories WHERE org = $1 AND namespace = $2 "
        "   AND memory_id = $8::text::uuid) AS erased_id, "
        "  (SELECT seq FROM loom.memory_current c WHERE (c.org, c.namespace, c.agent, "
        "   c.user_id, c.session_id, c.memory_key) = ($1, $2, $3, $4, $5, $6)) AS head_seq, "
        "  (SELECT c.row->>'tombstoned_at' IS NULL AND c.memory_id = $8::text::uuid "
        "   FROM loom.memory_current c WHERE (c.org, c.namespace, c.agent, c.user_id, "
        "   c.session_id, c.memory_key) = ($1, $2, $3, $4, $5, $6)) AS same_live_head, "
        "  EXISTS (SELECT 1 FROM loom.memory_held_writes h WHERE (h.org, h.namespace, "
        "   h.agent, h.user_id, h.session_id, h.memory_key) = ($1, $2, $3, $4, $5, $6) "
        "   AND h.verdict = 'held' AND h.held_at < $7) AS older_waiting",
        *t.key,
        t.held_at,
        t.memory_id,
    )
    erasures = [
        held_admission.Erasure(e["scope_type"], e["scope_value"], e["ended"])
        for e in await conn.fetch(
            "SELECT scope_type, scope_value, coalesce(completed_at, abandoned_at) AS ended "
            "FROM loom.erasure_ledger WHERE org = $1 AND (completed_at IS NULL AND "
            "abandoned_at IS NULL OR coalesce(completed_at, abandoned_at) > $2)",
            org,
            t.held_at,
        )
    ]
    superseded = int(facts["head_seq"] or 0) != base
    if t.operation == "memory.update_by_id" and not facts["same_live_head"]:
        superseded = True
    found = held_admission.outcome(
        erasures,
        namespace=namespace,
        user_id=user_id,
        held_at=t.held_at,
        erased_id=bool(facts["erased_id"]),
        superseded=superseded,
        older_waiting=bool(facts["older_waiting"]),
    )
    if found != "drop":
        return found, []
    return found, held_admission.dropping(
        erasures, namespace=namespace, user_id=user_id, held_at=t.held_at
    )


async def prejudge(t: Ticket) -> held_admission.Outcome | None:
    """What decides `t` before the write path runs; raises HeldLost when it is no longer
    this admission's."""
    async with pg.transaction() as conn:
        if not await _hold_locks(conn, t):
            return "defer"
        base = await _locked(conn, t)
        if base is None:
            raise HeldLost()
        return (await _judgement(conn, t, base))[0]


async def settle(
    t: Ticket,
    verdict: str,
    *,
    detail: str = "",
    failed: str = "",
    revision: dict[str, Any] | None = None,
) -> str | None:
    """Record a verdict reached without a commit, under the hold's locks: what decides `t`
    before the write path, read again there, wins over `verdict` (a drop, a deferral). The
    verdict recorded, or None when nothing was: a deferral, which keeps the lease until it
    ends, so the next pass takes another namespace's writes first; a `skip` behind an older
    write of its key, which ends the lease, as `release` does, so the write is taken again
    once that one is decided rather than a lease later; or `t` no longer this admission's. A
    deferral `failed` with a code no wait clears counts an attempt, and past
    `LOOM_PG_HELD_ADMISSION_MAX_ATTEMPTS` refuses `t` with it. A drop by an erasure records
    `t`'s text in each such erasure's refusals, as its step does. A merge records the
    `revision` it merged into."""
    async with pg.transaction() as conn:
        if not await _hold_locks(conn, t):
            return None  # an erasure of the scope runs: a wait, no attempt
        base = await _locked(conn, t)
        if base is None:
            return None
        found, by = await _judgement(conn, t, base)
        verdict = found or verdict
        hid = uuid.UUID(t.held_id)
        if verdict == "defer" and failed and not found:
            attempts = await conn.fetchval(
                "UPDATE loom.memory_held_writes SET attempts = attempts + 1 "
                "WHERE org = $1 AND held_id = $2 RETURNING attempts",
                t.org,
                hid,
            )
            if int(attempts) >= settings.pg_held_admission_max_attempts:
                verdict, detail = "refused", failed
        if verdict == "skip":
            await conn.execute(
                "UPDATE loom.memory_held_writes SET lease_until = now() "
                "WHERE org = $1 AND held_id = $2",
                t.org,
                hid,
            )
            return None
        if verdict == "defer":
            return None
        if verdict == "drop":
            gone = await conn.fetch(
                "DELETE FROM loom.memory_held_writes WHERE org = $1 AND held_id = $2 "
                "RETURNING org, namespace, agent, user_id, session_id, memory_key, "
                "request->'value' AS v",
                t.org,
                hid,
            )
            await _refuse_in(conn, held_admission.refusal_scopes(by), gone)
            return verdict
        await conn.execute(
            "UPDATE loom.memory_held_writes SET verdict = $3, verdict_at = now(), detail = $4, "
            "revision = $5, request = '{}', principal = '{}', lease_until = NULL "
            "WHERE org = $1 AND held_id = $2",
            t.org,
            hid,
            verdict,
            detail,
            revision if verdict == "merged" else None,
        )
        return verdict


async def record_in_commit(
    conn: Any,
    t: Ticket,
    stored: Sequence[Mapping[str, Any]],
    seqs: Sequence[tuple[str, str, int]],
) -> bool:
    """Inside a commit of the write path admitting `t`, under its locks and before its
    heads are written: a commit that writes `t`'s key judges `t` again against the heads
    it replaces (HeldLost, HeldNotAdmitted roll the commit back), records it admitted with
    the revision, and carries the base of the key's newer held writes to the new head, so
    this admission supersedes none of them. A commit to other keys leaves `t` alone.
    Whether it recorded the verdict, which counts once the transaction commits."""
    mine = [i for i, r in enumerate(stored) if identity_key(r) == t.key]
    if not mine:
        return False
    base = await _locked(conn, t)
    if base is None:
        raise HeldLost()
    found = (await _judgement(conn, t, base))[0]
    if found is not None:
        raise HeldNotAdmitted(found)
    # The key's head is its newest row, whose seq the commit writes to it (a commit may also
    # write an older version of the key).
    i = max(mine, key=lambda j: int(stored[j]["version"]))
    revision = {"memory_id": str(stored[i]["memory_id"]), "version": int(stored[i]["version"])}
    await conn.execute(
        "UPDATE loom.memory_held_writes SET verdict = 'admitted', verdict_at = now(), "
        "revision = $3, request = '{}', principal = '{}', lease_until = NULL "
        "WHERE org = $1 AND held_id = $2",
        t.org,
        uuid.UUID(t.held_id),
        revision,
    )
    await carry_base(conn, [t.key], [seqs[i][2]], [int(stored[i]["version"])], after=t.held_at)
    return True


async def carry_base(
    conn: Any,
    keys: Sequence[IdentityKey],
    seqs: Sequence[int],
    versions: Sequence[int],
    *,
    after: datetime | None = None,
    unchanged: Sequence[str] | None = None,
) -> None:
    """Move the base of the writes held to `keys` (held after `after`, when given) over
    the head the commit replaces to its new `seqs`: a commit that supersedes no held
    write (an admission of an older one, a `memory.delete_version`, the expiry pass), or,
    with `unchanged` (the new rows' value hashes), only over a live head of that value.
    Runs before the commit writes its heads, so `loom.memory_current` still holds the
    replaced one; a write whose base is older than it was superseded by a commit since,
    and stays so. A new row of a version below the head's (`versions`) does not become the
    head and moves no base."""
    await conn.execute(
        "UPDATE loom.memory_held_writes h SET base_seq = k.seq "
        "FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[], "
        "  $7::bigint[], $9::text[], $11::bigint[]) "
        "  AS k(org, namespace, agent, user_id, session_id, memory_key, seq, sha, version) "
        "WHERE (h.org, h.namespace, h.agent, h.user_id, h.session_id, h.memory_key) "
        "  = (k.org, k.namespace, k.agent, k.user_id, k.session_id, k.memory_key) "
        "AND h.verdict = 'held' AND ($8::timestamptz IS NULL OR h.held_at > $8) "
        "AND h.base_seq = coalesce((SELECT c.seq FROM loom.memory_current c "
        "  WHERE (c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key) "
        "  = (k.org, k.namespace, k.agent, k.user_id, k.session_id, k.memory_key)), 0) "
        "AND (NOT $10::boolean OR EXISTS (SELECT 1 FROM loom.memory_current c "
        "  WHERE (c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key) "
        "  = (k.org, k.namespace, k.agent, k.user_id, k.session_id, k.memory_key) "
        "  AND c.content_sha256 = k.sha AND c.row->>'tombstoned_at' IS NULL)) "
        # The upsert of the heads moves a head only to a version at or above its own.
        "AND NOT EXISTS (SELECT 1 FROM loom.memory_current c "
        "  WHERE (c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key) "
        "  = (k.org, k.namespace, k.agent, k.user_id, k.session_id, k.memory_key) "
        "  AND c.version > k.version)",
        *[[k[i] for k in keys] for i in range(6)],
        list(seqs),
        after,
        list(unchanged) if unchanged is not None else [""] * len(keys),
        unchanged is not None,
        [int(v) for v in versions],
    )


# The namespaces of a `namespace_list` erasure as a jsonb array (a JSON array, or one held
# under `namespaces`), NULL for any other scope or a value that holds none.
_LIST = """(CASE WHEN e.scope_type = 'namespace_list' AND pg_input_is_valid(e.scope_value, 'jsonb')
  THEN (SELECT CASE WHEN jsonb_typeof(l) = 'array' THEN l END
    FROM (SELECT CASE jsonb_typeof(v) WHEN 'object' THEN v -> 'namespaces' ELSE v END AS l
      FROM (SELECT e.scope_value::jsonb AS v) a) b) END)"""

# The whitespace Python's `str.strip` trims (`str.isspace`), at either end of a name.
_WS = r"[\s\x1c-\x1f\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]"
_STRIP = f"'^{_WS}+|{_WS}+$'"

# A list `parse_namespace_list` reads (non-empty strings) that leaves the namespace out.
_LIST_LEAVES_OUT = f"""({_LIST} IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(coalesce({_LIST}, '[]')) x
    WHERE jsonb_typeof(x) <> 'string' OR regexp_replace(x #>> '{{}}', {_STRIP}, '', 'g') = '')
  AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(coalesce({_LIST}, '[]')) n
    WHERE regexp_replace(n, {_STRIP}, '', 'g') = h.namespace))"""


# The pairs of a held write and an erasure that ended after it was held. A list it can read
# that leaves the namespace out does not reach the write, so it takes no slot of the sweep's
# limit; `covers` decides every other pair.
_PAIRS = (
    "SELECT h.org, h.held_id, h.namespace, h.agent, h.user_id, h.session_id, "
    "h.memory_key, h.held_at, h.request->'value' AS v, e.id AS erasure_id, e.scope_type, "
    "e.scope_value "
    "FROM loom.memory_held_writes h JOIN loom.erasure_ledger e ON e.org = h.org "
    "AND coalesce(e.completed_at, e.abandoned_at) > h.held_at "
    "AND (e.scope_type <> 'namespace' OR e.scope_value = h.namespace) "
    "AND (e.scope_type <> 'user_id' OR e.scope_value = h.user_id) "
    f"AND NOT {_LIST_LEAVES_OUT} "
    "WHERE h.verdict = 'held'"
)
# A page of the pairs past the cursor ($2, $3, $4), in held order, then erasure id.
_SWEPT_PAGE = (
    f"{_PAIRS} AND ($2 = '' OR (h.held_at, h.held_id::text, e.id::text) > "
    "($2::timestamptz, $3, $4)) ORDER BY h.held_at, h.held_id::text, e.id::text LIMIT $1"
)


async def _refuse_in(conn: Any, scopes: set[str | None], rows: Sequence[Mapping[str, Any]]) -> None:
    """Record the text of the dropped held writes `rows` in the refusals of each of
    `scopes` (`held_admission.refusal_scopes`), as each erasure's step does."""
    for user in scopes:
        await refusals.record_postgres(
            conn,
            refusals.held_text_rows(rows),
            scope_kind="namespace" if user is None else "user_id",
            scope_value=user,
        )


async def sweep_erased(limit: int, after: str = "") -> tuple[int, str]:
    """Delete the held writes that an erasure which ended after they were held covers,
    from up to `limit` pairs of a write and an erasure held after the cursor `after`,
    recording their text in its refusals as the erasure's Postgres step does: a held write
    the step did not see (held by a build that does not know the table's erasure, or past
    the step) is gone after the passes its backlog takes. Needs no embedder. The count
    deleted, and the cursor the next pass starts from: past the last pair read, so pairs
    it leaves (below, or a scope it reads as not covering the write) do not hold back
    later ones; '' to start again once a pass reads fewer than `limit`. The pass takes the
    writer locks of the writes' scopes before their rows, as a commit does; it leaves the
    writes of an org a user erasure is running in, of a namespace another erasure is
    running in, and the rows another statement holds, to a pass after the cursor starts
    again."""
    held_at, held_id, erasure_id = after.split("|") if after else ("", "", "")
    async with pg.transaction() as conn:
        read = await conn.fetch(_SWEPT_PAGE, int(limit), held_at, held_id, erasure_id)
        unerased = {
            scope
            for scope in {(r["org"], r["namespace"]) for r in read}
            if await refusals.try_lock_unerased(conn, *scope)
        }
        kept = [r for r in read if (r["org"], r["namespace"]) in unerased]
        await refusals.lock_postgres(conn, kept)
        # Every pair of the writes it keeps, those past the page included, so a write it
        # deletes has its text refused under each erasure that covers it.
        ids = {(r["org"], r["held_id"]) for r in kept}
        rows = await conn.fetch(
            f"{_PAIRS} AND (h.org, h.held_id) IN (SELECT * FROM unnest($1::text[], $2::uuid[])) "
            "FOR UPDATE OF h SKIP LOCKED",
            [org for org, _ in ids],
            [held for _, held in ids],
        )
        gone: dict[tuple[str, uuid.UUID], Mapping[str, Any]] = {}
        by_scope: dict[str | None, dict[tuple[str, uuid.UUID], Mapping[str, Any]]] = {}
        for r in rows:
            erasure = held_admission.Erasure(r["scope_type"], r["scope_value"], None)
            if held_admission.covers(erasure, namespace=r["namespace"], user_id=r["user_id"]):
                gone.setdefault((r["org"], r["held_id"]), r)
                for scope in held_admission.refusal_scopes([erasure]):
                    by_scope.setdefault(scope, {})[(r["org"], r["held_id"])] = r
        for user, scoped in by_scope.items():
            await _refuse_in(conn, {user}, list(scoped.values()))
        if gone:
            await conn.execute(
                "DELETE FROM loom.memory_held_writes h USING unnest($1::text[], $2::uuid[]) "
                "AS g(org, held_id) WHERE (h.org, h.held_id) = (g.org, g.held_id)",
                [org for org, _ in gone],
                [held_id for _, held_id in gone],
            )
    if len(read) < limit:
        return len(gone), ""
    last = read[-1]
    return len(gone), f"{last['held_at'].isoformat()}|{last['held_id']}|{last['erasure_id']}"


# An erasure page deletes decided rows too: the sweep skips the ones it holds.
SWEEP_VERDICTS = (
    "WITH gone AS (DELETE FROM loom.memory_held_writes h USING (SELECT org, held_id "
    "  FROM loom.memory_held_writes WHERE verdict <> 'held' "
    "  AND verdict_at < now() - make_interval(hours => $1) LIMIT $2 "
    "  FOR UPDATE SKIP LOCKED) d "
    "WHERE (h.org, h.held_id) = (d.org, d.held_id) RETURNING 1) "
    "SELECT count(*) FROM gone"
)


async def sweep_verdicts(retention_hours: float, limit: int) -> int:
    """Delete up to `limit` verdicts older than `retention_hours` (`memory.held_status`
    answers for them meanwhile)."""
    removed = await pg.fetchval(SWEEP_VERDICTS, float(retention_hours), int(limit))
    return int(removed or 0)
