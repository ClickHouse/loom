"""What a read of a namespace's records does before its first statement is sent, under
the request's label scope of the namespace (`admit_record_read`). It admits three reads:
memory.record.query with no time field (`records._matching`, for an audience too),
memory.record.query at a past time (`past_time_records.query_at`), and
memory.record.conflicts (`records.handle_memory_record_conflicts`), each statement the
erasure fence has it send again over the records included.

Each holds the request's store figures back, for every request and whatever its statement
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
    """Admit a read of `namespace`'s records under `label`: memory.record.query, at
    present or at a past time, and memory.record.conflicts. Its statement reads the
    namespace's records and the versions of their writers' memory rows under the
    namespace's name and its derived shadow's (`record_writers.writer_high`), those of a
    record it leaves out among them, so the request's store figures are held back for
    every request (`request_work.withhold_store_parts`): decided before the statement,
    whatever it finds and whatever `label` reads. That covers each statement the erasure
    fence has the read send again. Then the writers' rows are waited for
    (`_writers_published`)."""
    # A read of records reports no store figures.
    request_work.withhold_store_parts()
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
