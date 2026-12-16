"""Cache generations under the Postgres authority: one counter per (org, kind) of change
that a process cache keeps (`loom.cache_generations`), bumped in the change's own
transaction and announced on the `loom_generation` channel once it has committed. Every web
process listens (`server/core/pg_listen.py`) and moves the grant cache's marks
(`server/core/grant_cache.py`).

A notice is `kind:generation:org[:namespace]`, the namespace last so a reserved name that
holds ':' still parses.

No transaction that writes a head, a generation or the policy notifies. PostgreSQL holds its
notify queue lock from a notifying commit's start to its end, the synchronous standby's wait
included, so a head write that notified would hold its org's policy lock while it queued
behind every notifying commit of the cell, and the org's memory commits would queue behind
it. `notify` runs after the commit, in a transaction of its own that waits for no flush and
no standby, awaited by the writer in every process (a CLI command's `asyncio.run` would
cancel a task left behind). The generation row is the durable record: a notice lost to a
crash between the two commits, or to a notify that failed twice, leaves the change to the
caches' TTL, and a listener that reconnects reads every row.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from typing import Any

from server.core import pg
from server.core.logging_config import log_value

log = logging.getLogger(__name__)

CHANNEL = "loom_generation"

_BUMP = (
    "INSERT INTO loom.cache_generations AS g (org, kind, generation) VALUES ($1, $2, 1) "
    "ON CONFLICT (org, kind) DO UPDATE SET generation = g.generation + 1 "
    "RETURNING generation"
)
# The commit of this statement's own transaction waits for no WAL flush and no standby.
_NOTIFY = (
    "SELECT set_config('synchronous_commit', 'off', true), pg_notify($1, n) "
    "FROM unnest($2::text[]) AS n"
)
READ_ALL = "SELECT org, kind, generation FROM loom.cache_generations"


def notice(kind: str, generation: int, org: str, namespace: str = "") -> str:
    head = f"{kind}:{generation}:{org}"
    return f"{head}:{namespace}" if namespace else head


async def bump(conn: Any, org: str, kinds: Iterable[str], namespace: str = "") -> list[str]:
    """Bump `org`'s generation of each of `kinds` in the caller's transaction, in sorted
    order (the lock order: two transactions taking one org's rows never wait on each
    other in a cycle), and return the notices to send once it commits."""
    notices = []
    for kind in sorted(set(kinds)):
        generation = await conn.fetchval(_BUMP, org, kind)
        notices.append(notice(kind, int(generation), org, namespace))
    return notices


async def notify(notices: Sequence[str]) -> None:
    """Send `notices`, after the commit that bumped them: one statement in a transaction
    of its own, tried twice, then logged."""
    if not notices:
        return
    for attempt in (1, 2):
        try:
            await pg.execute(_NOTIFY, CHANNEL, list(notices))
            return
        except Exception as e:  # noqa: BLE001 — the change committed; the caches' TTL bounds it
            if attempt == 2:
                log.warning(
                    "cache generations: notices %s not sent: %s",
                    log_value(", ".join(notices)),
                    log_value(e),
                )
