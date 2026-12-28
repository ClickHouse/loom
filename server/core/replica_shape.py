"""How the ClickHouse that holds the read receipts is laid out: one server, two
self-hosted replicas, three or more, or shared storage.

A quorum insert waits for a majority of its table's replicas, which on two replicas is
both: while one is down, every read that must commit its receipts before its reply is
refused (`audit_reads_required`). The shape is read for the notices that say so
(`server.insights.app.setting_notices`), never for a request.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from server.core.ch_names import database

# The receipt table's engine and replica counts; no row when the table does not exist.
SHAPE_SQL = """
SELECT t.engine AS engine,
       ifNull(r.total_replicas, 0) AS total_replicas,
       ifNull(r.active_replicas, 0) AS active_replicas
FROM system.tables AS t
LEFT JOIN (
    SELECT database, table, total_replicas, active_replicas
    FROM system.replicas
    WHERE database = {db:String} AND table = 'read_receipts'
) AS r ON r.database = t.database AND r.table = t.name
WHERE t.database = {db:String} AND t.name = 'read_receipts'
"""

Kind = Literal[
    "single_server", "two_replica_self_hosted", "quorum_replicas", "shared_storage", "unknown"
]


@dataclass(frozen=True)
class ReplicaShape:
    kind: Kind
    # The table's replicas, and those active now; 0 where the engine has none.
    replicas: int = 0
    active: int = 0


def classify(rows: Sequence[Mapping[str, Any]]) -> ReplicaShape:
    """The shape `SHAPE_SQL`'s rows describe: `unknown` with no row, `shared_storage` for a
    Shared engine, `single_server` for an engine that is not Replicated or for one
    replica, `two_replica_self_hosted` for two and `quorum_replicas` for three or more."""
    if not rows:
        return ReplicaShape("unknown")
    row = rows[0]
    engine = str(row["engine"])
    replicas, active = int(row["total_replicas"] or 0), int(row["active_replicas"] or 0)
    if engine.startswith("Shared"):
        return ReplicaShape("shared_storage", replicas, active)
    if not engine.startswith("Replicated") or replicas <= 1:
        return ReplicaShape("single_server", replicas, active)
    kind: Kind = "two_replica_self_hosted" if replicas == 2 else "quorum_replicas"
    return ReplicaShape(kind, replicas, active)


async def read_shape(ch: Any) -> ReplicaShape:
    """The shape now, read from `system.tables` and `system.replicas`. Raises when they
    cannot be read."""
    return classify(await ch.query_all(SHAPE_SQL, {"db": database()}))
