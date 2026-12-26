"""A source worker's originals: a file it uploads under its turn's claim and puts as the
source's copy, read by the format its name and media type give. A document is extracted
in the put, an audio or video file is transcribed by a source media job, and a transcript
is converted by the server.

Pure and I/O-free.
"""

from __future__ import annotations

from typing import Final, Literal

from server.core.document_formats import MEDIA_FORMATS, SERVER_FORMATS

# The migration whose build first takes a worker's original; the number is the file's.
WORKER_ORIGINALS_MIGRATION: Final = 425
# The word the claim answer's `server_features` lists once every live process runs it.
ORIGINALS: Final = "originals"
# The header a claim upload carries its turn's claim in: never the query, which an access
# log or a proxy in front records with the request line.
CLAIM_HEADER: Final = "X-Loom-Source-Claim"

PayloadKind = Literal["text", "original", "transcript"]
ObjectKind = Literal["media", "transcript", "document"]


def kind_of(fmt: str) -> ObjectKind:
    """How a put's original of format `fmt` is written: `media` (audio, video) by a source
    media job, `transcript` converted by the server, `document` extracted in the put."""
    if fmt in MEDIA_FORMATS:
        return "media"
    if fmt in SERVER_FORMATS:
        return "transcript"
    return "document"


# Every status a put may answer. A worker that does not know one fails its turn on it, so
# a worker sends an original only once the claim lists ORIGINALS, and only a put that
# sent one is answered the last six.
PUT_STATUSES: Final = (
    "stored",
    "unchanged",
    "too_large",
    "over_cap",
    "over_budget",
    "access_missing",
    "queued",
    "upload_required",
    "object_mismatch",
    "no_extractor",
    "extraction_failed",
    "extractor_unavailable",
)


__all__ = [
    "CLAIM_HEADER",
    "ORIGINALS",
    "PUT_STATUSES",
    "WORKER_ORIGINALS_MIGRATION",
    "ObjectKind",
    "PayloadKind",
    "kind_of",
]
