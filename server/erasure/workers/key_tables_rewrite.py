"""key_tables_rewrite — rewrites `loom.content_key_wraps` and `loom.answer_keys` while
deletes in them are owed a rewrite, so a retired wrap or an erased answer key leaves its
table's file, and `pg_statistic` while migration 154 owes its rewrite (storage-authority.md,
"Content keys"). Runs only under the Postgres authority, on the leader, every minute.

Each table holds one or two rows an org: `VACUUM FULL` copies it in a moment, under a 50 ms
lock timeout, after every snapshot older than its count has ended (`key_tables.rewrite`). A
lock it does not get within that, or a key table's copy that runs past its 150 ms statement
timeout, is counted `busy` and tried again at the next pass, and a table whose rewrite keeps
giving up shows in `loom.pg.content_keys.overdue_s`. A table its role may not vacuum,
`pg_statistic` when the role does not own the database, is counted `refused`. The snapshot
waits end at 80% of the pass deadline, counted `waiting`, and a table whose rewrite fails is
noted and leaves the others theirs. It is a worker of its own so none of its waits holds a
retirement's walk.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter

from server.core import election_fence
from server.erasure.store import key_tables
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "key_tables_rewrite"
# not a setting: the share of the pass deadline the snapshot waits may take
_WAIT_SHARE = 0.8


async def run_pass() -> dict[str, int]:
    """Rewrite each table of keys a rewrite owes."""
    with record_pass(WORKER) as rec:
        outcome: Counter[str] = Counter()
        rec.outcome = outcome
        owed = await key_tables.owed()
        if not owed:
            pass_context.mark_idle()
        left = pass_context.time_left()
        until = time.monotonic() + _WAIT_SHARE * left if math.isfinite(left) else math.inf
        for table in owed:
            pass_context.check_stop()
            try:
                outcome[await key_tables.rewrite(table, until=until)] += 1
            except election_fence.TermEnded:
                raise  # the term this pass writes in has ended
            except Exception as e:  # noqa: BLE001 — a failed table holds back no other
                log.warning("content keys: the rewrite of %s failed: %s", table, type(e).__name__)
                pass_context.note_failure(e, f"rewrite {table}")
        return dict(outcome)
