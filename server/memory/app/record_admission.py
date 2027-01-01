"""What a read of a namespace's records does before its first statement is sent, under
the request's label scope of the namespace. It admits three reads: memory.record.query
with no time field (`records._matching`, for an audience too), memory.record.query at a
past time (`past_time_records.query_at`), and memory.record.conflicts
(`records.handle_memory_record_conflicts`), each statement the erasure fence has it send
again over the records included.

Each holds the request's store figures back where they could tell a row the request is not
served from no row, decided by the scope and the org before the statement, whatever it
finds. Each that judges records by the label of their writers' memory rows
(`judges_writers`) reads ClickHouse's copy of those rows, which under the Postgres
authority trails their commits, so it first waits at the namespace's delivery barrier.
Every one tests those rows' versions for `high` in its statement, which adds no wait.
memory.record.query builds its statement before it is admitted, so a malformed query
answers its 400 before any wait."""

from __future__ import annotations

from server.core import label_scope, pg, request_work
from server.memory.store.record_query import judges_writers


async def admit_record_read(org: str, namespace: str, label: label_scope.LabelScope) -> None:
    """Admit memory.record.query of `namespace`'s records under `label`, at present or at a
    past time. The records carry labels and a derived shadow holds some, so the scope holds
    the request's store figures back as every read of labelled rows at keys does
    (`request_work.withhold_store_parts_under`): a scope whose condition reads a label
    column judges records after `FINAL`, its statement reading versions and, past a
    removal, writers' rows the request is not served. Then the writers' rows are waited
    for (`_writers_published`)."""
    await request_work.withhold_store_parts_under(org, label)
    await _writers_published(org, namespace, label)


async def admit_conflicts_read(org: str, namespace: str, label: label_scope.LabelScope) -> None:
    """Admit memory.record.conflicts of `namespace` under `label`. The statement judges
    the conflict rows' records under any scope: it reads the records and the versions of
    their writers' rows under the namespace's name and its derived shadow's
    (`record_query._high_records`), so it holds the request's store figures back as a
    read of labelled rows at keys does, decided by the scope and the org before the
    statement, whatever it finds (`request_work.withhold_store_parts_under`): always
    under a scope whose condition reads a label column, and under the plain filter in an
    org that may hold a labelled row. That covers each statement the erasure fence has
    the read send again without the records it holds. Then the writers' rows are waited
    for (`_writers_published`)."""
    await request_work.withhold_store_parts_under(org, label)
    await _writers_published(org, namespace, label)


async def _writers_published(org: str, namespace: str, label: label_scope.LabelScope) -> None:
    """Under the Postgres authority, for a scope that judges records by the label of their
    writers' rows (`judges_writers`), wait at `namespace`'s delivery barrier until
    ClickHouse holds every memory row the namespace committed; 503 PROJECTION_BEHIND past
    the wait or while a delivery owing one is parked (`pg_validation.admit_review_rows`)."""
    if pg.enabled() and judges_writers(label, namespace):
        from server.memory.app.search import pg_validation

        # Every revision, whatever the caller reads: a writer's row it does not read hides
        # that writer's records only once ClickHouse holds it.
        await pg_validation.admit_review_rows(org, [namespace])
