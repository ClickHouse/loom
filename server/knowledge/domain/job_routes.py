"""The extractor route of a queued ingestion job, as the queue reads it.

A job is queued with the format its route is read by (`route_format`), so a queue read
leaves out the jobs routed to an extractor service the process holds by that format and
the job's media type (`held_routes`), as `extractors.endpoint_for` routes them, without
reading a job's name or options. A job's file is read by the format the build that queued
it declared (`job_declared_format`).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from server.core.document_formats import (
    DEFAULT_FORMAT,
    MAIL_FORMAT,
    MEDIA_FORMATS,
    SERVER_FORMATS,
    media_type_of,
    read_format,
    routed_format_of,
)


def job_declared_format(name: str, media_type: str, declared: str) -> str:
    """The format an ingestion job's file is declared as, as the build that queued the job
    read it: `declared`, its options' own, else text for a file named or typed as mail. A
    build that threads mail queues a mail job declared `mail`, so a mail file's job that
    declares no format is an older build's, which read the file as text."""
    if declared or read_format(name, media_type) != MAIL_FORMAT:
        return declared
    return DEFAULT_FORMAT


def route_format(job: Mapping[str, Any]) -> str:
    """The format the route of `job`'s run is read by (`ingest_run.route_of`): an audio or
    video job's own `format`, its transcriber's; else the format `read_format` reads from
    its name, media type and declared format (`job_declared_format`, text for a mail file
    an older build queued), '' for one the server converts (a transcript, mail) and for a
    name or a declared format `read_format` refuses."""
    own = str(job.get("format") or "")
    if own in MEDIA_FORMATS:
        return own
    declared = str(json.loads(job.get("options") or "{}").get("format") or "")
    name, media_type = str(job.get("filename") or ""), str(job.get("content_type") or "")
    fmt = read_format(name, media_type, job_declared_format(name, media_type, declared))
    return "" if fmt in SERVER_FORMATS else fmt


@dataclass(frozen=True)
class HeldRoutes:
    """The jobs a queue read leaves out for their held extractor service, by the format
    their route is read by and their media type (`routing_media_type`), as
    `extractors.endpoint_for` routes them: a format whose own route is held (`own`); a
    format with no route of its own while the default service is held (`by_default`),
    unless a route keyed by the job's media type that is not held takes it (`kept`,
    "format media-type" pairs); and a format with no route of its own whose media type's
    route is held (`by_media`, the same pairs)."""

    own: tuple[str, ...] = ()
    by_default: tuple[str, ...] = ()
    by_media: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.own or self.by_default or self.by_media)


# No route held: a queue read leaves no job out for its route.
NONE_HELD = HeldRoutes()


def held_routes(
    held: Collection[str], routes: Mapping[str, str], default: str, formats: Iterable[str]
) -> HeldRoutes:
    """The `HeldRoutes` of the services at the `held` URLs among `formats`' routes:
    `routes` is the deployment's format or media type → URL
    (`document_extractor_routes`), `default` the URL a document format with no route of
    its own goes to."""
    if not held:
        return NONE_HELD
    lane = tuple(formats)
    own = tuple(f for f in lane if routes.get(f) and routes[f].rstrip("/") in held)
    default_held = bool(default) and default.rstrip("/") in held
    by_default = tuple(
        f for f in lane if default_held and not routes.get(f) and f not in MEDIA_FORMATS
    )
    by_media: list[str] = []
    kept: list[str] = []
    for key, url in routes.items():
        fmt = routed_format_of(key)
        if not url or fmt not in lane or routes.get(fmt):
            continue
        pair = f"{fmt} {media_type_of(key)}"
        if url.rstrip("/") in held:
            by_media.append(pair)
        elif fmt in by_default:
            kept.append(pair)
    return HeldRoutes(own, by_default, tuple(sorted(by_media)), tuple(sorted(kept)))
