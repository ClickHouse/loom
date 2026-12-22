"""The queue read's held-route condition (`ingestions.held_sql`, `pg_jobs._up`) over one
job, for the fakes of the queue read: `test_job_routes.py` checks it against the router
and, under clickhouse-local, against the statement."""

from __future__ import annotations

from server.core.document_formats import media_type_of
from server.knowledge.domain.job_routes import HeldRoutes


def held_out(held: HeldRoutes, fmt: str, content_type: str) -> bool:
    """Whether the queue read leaves out a job whose route is read by `fmt` (its
    `route_format`, a transcription's `format`), of `content_type`."""
    pair = f"{fmt} {media_type_of(content_type)}"
    return (
        fmt in held.own
        or pair in held.by_media
        or (fmt in held.by_default and pair not in held.kept)
    )
