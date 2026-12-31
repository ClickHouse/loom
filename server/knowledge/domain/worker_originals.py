"""A source worker's originals: a file it uploads under its turn's claim and puts as the
source's copy, read by the format its name and media type give. A document is extracted
in the put, an audio or video file is transcribed by a source media job, and a transcript
is converted by the server.

Pure and I/O-free.
"""

from __future__ import annotations

from typing import Final, Literal

from server.core.document_formats import (
    DEFAULT_FORMAT,
    MAIL_FORMAT,
    MEDIA_FORMATS,
    TRANSCRIPT_FORMAT,
    format_of,
)

# The migration whose build first takes a worker's original; the number is the file's.
WORKER_ORIGINALS_MIGRATION: Final = 425
# The word the claim answer's `server_features` lists once every live process runs it.
ORIGINALS: Final = "originals"
# The header a claim upload carries its turn's claim in: never the query, which an access
# log or a proxy in front records with the request line.
CLAIM_HEADER: Final = "X-Loom-Source-Claim"

PayloadKind = Literal["text", "original", "transcript"]
ObjectKind = Literal["media", "transcript", "document"]


def original_format(name: str, media_type: str) -> str:
    """The format a put's original named `name` of `media_type` is read by (`format_of`,
    a ValueError for one it refuses): a mail file as text, since a worker sends its mail
    as email thread records and the server threads only an ingest's mail file."""
    fmt = format_of(name, media_type)
    return DEFAULT_FORMAT if fmt == MAIL_FORMAT else fmt


def kind_of(fmt: str) -> ObjectKind:
    """How a put's original of format `fmt` is written: `media` (audio, video) by a source
    media job, `transcript` converted by the server, `document` extracted in the put."""
    if fmt in MEDIA_FORMATS:
        return "media"
    if fmt == TRANSCRIPT_FORMAT:
        return "transcript"
    return "document"


__all__ = [
    "CLAIM_HEADER",
    "ORIGINALS",
    "WORKER_ORIGINALS_MIGRATION",
    "ObjectKind",
    "PayloadKind",
    "kind_of",
    "original_format",
]
