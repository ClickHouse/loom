"""The queue read's held-route condition (`ingestions.held_sql`, `pg_jobs._up`) over one
job, for the fakes of the queue read: `test_job_routes.py` checks it against the router
and, under clickhouse-local, against the statement, and
`tests/integration/test_knowledge_job_leases_pg.py` against the Postgres statement, both
over the deployments of `CASES` and the media types of `CONTENT_TYPES`."""

from __future__ import annotations

from server.core.document_formats import KNOWN_FORMATS, MEDIA_FORMATS, routing_media_type
from server.knowledge.domain.job_routes import HeldRoutes
from server.knowledge.store.ingestions import Lane

# Each case: the deployment's routes, its default extractor and the services held.
CASES: dict[str, tuple[dict[str, str], str, set[str]]] = {
    "the default service": ({"pdf": "http://pdf"}, "http://word:9000", {"http://word:9000"}),
    "a format's own route": ({"pdf": "http://pdf/"}, "http://word", {"http://pdf"}),
    "a media type's route": ({"text/csv": "http://csv"}, "http://word", {"http://csv"}),
    "the default, a media type's route up": (
        {"text/csv": "http://csv"},
        "http://word",
        {"http://word"},
    ),
    "the default and a format's route": (
        {"pdf": "http://pdf", "text/csv": "http://csv"},
        "http://word",
        {"http://word", "http://pdf"},
    ),
    "a transcriber": ({"audio": "http://stt", "video/mp4": "http://vid"}, "", {"http://stt"}),
    "a media type's transcriber": (
        {"audio": "http://stt", "video/mp4": "http://vid"},
        "http://word",
        {"http://vid"},
    ),
    "a markdown media type's route": ({"text/markdown": "http://md"}, "http://word", {"http://md"}),
}
CONTENT_TYPES = [
    "",
    "text/csv; charset=utf-8",
    "TEXT/CSV",
    "application/pdf",
    "text/plain",
    "video/mp4",
    "audio/mpeg",
    "application/octet-stream",
    "text/csv\t; charset=utf-8",
    "\x0btext/csv",
    "text/markdown",
    "TEXT/MAR\u212aDOWN",
]
LANES = {Lane.INGEST: KNOWN_FORMATS, Lane.TRANSCRIBE: MEDIA_FORMATS}


def held_out(held: HeldRoutes, fmt: str, content_type: str) -> bool:
    """Whether the queue read leaves out a job whose route is read by `fmt` (its
    `route_format`, a transcription's `format`), of `content_type`."""
    pair = f"{fmt} {routing_media_type(content_type)}"
    return (
        fmt in held.own
        or pair in held.by_media
        or (fmt in held.by_default and pair not in held.kept)
    )
