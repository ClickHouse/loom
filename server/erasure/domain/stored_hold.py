"""The erasure hold on a write of stored rows that memory intake does not check: a
document's row and head, a working-memory block, a context offload, and a conversation
turn, its vector and its save.

A namespace erasure erases the namespace's derived shadow with it (`erased_scope`), and a
session erasure its session's turns under both names, so the write is judged by the
target of the namespace it stores under (`naming.target_of`). While an erasure of that
target, of a list that names it, of a scope type this build does not know, or of the
turn's own session is unfinished, the write is refused with the retryable
`ErasureUnfinished` before anything is sent: admitted, it could land after the step that
erases its table, where only the residue census would find it, or after the census, where
nothing would. A user scope and a speaker scope hold none of these writes
(`may_cover_stored`).

The read runs right before the write. Under the Postgres authority a document's head, a
block and a save read it on the write's transaction, after the lock the erasure's step
takes, so a write the read lets through commits before that step deletes. One text for
each ledger, as `ledger_sql` holds the fence's.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core.errors import ErasureUnfinished
from server.core.naming import target_of
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
from server.erasure.domain.ledger_sql import LIVE_SESSION_ROWS
from server.erasure.domain.scopes import may_cover_intake

# The erasures a read takes. A full page holds the write: the erasures past it go unread.
ROWS = 100

# The org's erasures that will still run (queued, in progress, or failed and not
# abandoned) whose scope may name the target `target`: its namespace scope, its sessions'
# scopes, and every other scope type but a user's and a speaker's, judged by the caller
# (namespace lists). A session row past its 6 days is a straggler checkpoint
# (`LIVE_SESSION_ROWS`). As memory intake's read (`refusals._CH_OPEN_ERASURES`), the org
# and scope filters go in PREWHERE, so FINAL collapses the org's rows only.
CH_OPEN = f"""SELECT scope_type, scope_value FROM loom.erasure_requests FINAL
PREWHERE org = {{org:String}}
  AND (scope_type NOT IN ('namespace', 'session', 'speaker', 'user_id')
       OR (scope_type = 'namespace' AND scope_value = {{target:String}})
       OR (scope_type = 'session'
           AND JSONExtractString(scope_value, 'namespace') = {{target:String}}))
WHERE status IN ('queued', 'in_progress', 'failed')
  AND NOT startsWith(failure_reason, {{abandoned:String}})
  AND {LIVE_SESSION_ROWS}
LIMIT {{rows:UInt32}}"""

# The same erasures on the Postgres ledger: not completed and not abandoned. A CASE, since
# Postgres orders no AND/OR operands and only a session's value is JSON.
PG_OPEN = (
    "SELECT scope_type, scope_value FROM loom.erasure_ledger "
    "WHERE org = $1 AND completed_at IS NULL AND abandoned_at IS NULL "
    "AND CASE scope_type WHEN 'namespace' THEN scope_value = $2 "
    "WHEN 'session' THEN scope_value::jsonb->>'namespace' = $2 "
    "WHEN 'user_id' THEN false WHEN 'speaker' THEN false ELSE true END LIMIT $3"
)


def ch_params(org: str, namespace: str) -> dict[str, Any]:
    """What `CH_OPEN` binds for a write stored under `namespace`."""
    return {
        "org": org,
        "target": target_of(namespace),
        "abandoned": ABANDONED_REASON_PREFIX,
        "rows": ROWS,
    }


def pg_args(org: str, namespace: str) -> tuple[str, str, int]:
    """What `PG_OPEN` binds for a write stored under `namespace`."""
    return org, target_of(namespace), ROWS


def may_cover_stored(
    scope_type: str, scope_value: str, namespace: str, sessions: Collection[str] = ()
) -> bool:
    """Whether an unfinished erasure holds back a write stored under `namespace` whose
    session ids (a conversation turn's thread) are `sessions`: judged as memory intake
    judges it (`scopes.may_cover_intake`) for the namespace's target, but that a user scope
    holds none. A user's saga deletes the rows the person wrote across the organization,
    and holding every write of the organization while it runs would stop its documents,
    blocks and conversations; a speaker's saga writes discussion documents itself."""
    if scope_type in ("user_id", "speaker"):
        return False
    return may_cover_intake(scope_type, scope_value, target_of(namespace), sessions)


def refuse_held(
    rows: Sequence[Mapping[str, Any]],
    namespace: str,
    sessions: Collection[str] = (),
    *,
    what: str,
) -> None:
    """Raise `ErasureUnfinished` when the ledger read's `rows` list an erasure that holds
    back `what`, a write stored under `namespace` whose session ids are `sessions`
    (`may_cover_stored`), or a full page of them. It holds the whole namespace unless only
    session scopes hold it."""
    listed = [(str(r["scope_type"]), str(r["scope_value"])) for r in rows]
    full = len(listed) >= ROWS
    if full or any(may_cover_stored(t, v, namespace, sessions) for t, v in listed):
        whole = full or any(may_cover_stored(t, v, namespace) for t, v in listed)
        raise ErasureUnfinished(
            f"{what} waits for an unfinished erasure that may reach it", whole_namespace=whole
        )
