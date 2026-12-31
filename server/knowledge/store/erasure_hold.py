"""The erasure hold on the knowledge plane's stored rows (`server.erasure.domain.stored_hold`):
a document's row and head, and a conversation turn, its vector and its save."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from server.core import pg
from server.core.ch import decision_reads, sequential_reads
from server.core.errors import ErasureUnfinished
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain import stored_hold

# What a document's row or head is refused as: a write's own row, or the tombstone of a
# document a write removes in passing (`write_refused`).
DOCUMENT_WRITE = "A document write"


def write_refused(*, whole_namespace: bool) -> ErasureUnfinished:
    """The refusal of a document write that an unfinished erasure holds back, worded as
    `hold` words it for `DOCUMENT_WRITE`."""
    return stored_hold.unfinished(DOCUMENT_WRITE, whole_namespace=whole_namespace)


async def hold(
    org: str,
    namespace: str,
    *,
    what: str,
    sessions: Collection[str] = (),
    conn: Any = None,
    ch: _CHClient | None = None,
) -> None:
    """Refuse `what`, a write stored under `namespace` whose session ids are `sessions`,
    with `ErasureUnfinished` while an unfinished erasure holds it back
    (`stored_hold.refuse_held`). Read on the authority's ledger: Postgres's on the write's
    transaction `conn` when it passes one, ClickHouse's with sequential consistency, so an
    erasure another replica just registered holds it."""
    if conn is not None:
        rows = await conn.fetch(stored_hold.PG_OPEN, *stored_hold.pg_args(org, namespace, sessions))
    elif pg.enabled():
        rows = await pg.fetch(stored_hold.PG_OPEN, *stored_hold.pg_args(org, namespace, sessions))
    else:
        client = ch or _default_client()
        with sequential_reads(), decision_reads():
            rows = await client.query_all(
                stored_hold.CH_OPEN, params=stored_hold.ch_params(org, namespace, sessions)
            )
    stored_hold.refuse_held(rows, namespace, sessions, what=what)
