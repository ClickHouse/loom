"""The label scope that memory.record.query and the records count read a namespace's records under.

memory.record.query's page statement (now, for an audience and at a past time, with the
history start after it) and the count of the namespace's records each judge a record by
its writer's memory row while the scope leaves out a removal of the namespace
(`record_query.judges_writers`). `records_scope` builds that scope, holds the request's
store figures back by it and, under the Postgres authority, takes the request to the
barrier for the writers' rows before the caller's first statement.
"""

from __future__ import annotations

from server.core import label_scope, pg, request_work
from server.memory.store.record_query import judges_writers


async def records_scope(org: str, namespace: str) -> label_scope.LabelScope:
    """The request's label scope of `namespace` for a statement over its records. The
    request's store figures are held back by the scope first
    (`request_work.withhold_store_parts_under`): the statement prunes by the names and
    judges each record after the merge, whatever it finds. Under the Postgres authority
    ClickHouse's copy of a writer's row trails its commit, so a scope that judges writers
    then reaches the namespace's delivery barrier for memory rows
    (`pg_validation.admit_review_rows`): a writer's row whose removal ClickHouse lacks
    would leave its record served or counted. The scope decides whether the request
    reaches the barrier, and the deliveries the namespace owes and, on self-managed
    replicas, its unconfirmed markers decide whether it waits there
    (`pg_validation.admit_seen`): with nothing owed and no unconfirmed marker it reads at
    once, and it answers 503 PROJECTION_BEHIND while a delivery is parked, or when a
    delivery is still unpublished or a marker unconfirmed after
    `LOOM_PG_PROJECTION_WAIT_MS`."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled() and judges_writers(label, namespace):
        # Imported at the call: the search package's handler reaches `records` again
        # (through `decision_trust`, `decision_mirror` and `knowledge.app.findings`), so a
        # module-level import leaves `records` half-initialized.
        from server.memory.app.search import pg_validation

        await pg_validation.admit_review_rows(org, [namespace])
    return label
