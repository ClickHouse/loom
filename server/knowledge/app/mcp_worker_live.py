"""Transient selected reads and their publication check."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit
from uuid import UUID

from server.core.diagnostics import private_work
from server.knowledge.app.mcp_worker_read import (
    WorkerReadChannel,
    WorkerReadRefused,
    WorkerReadScope,
)
from server.knowledge.domain.mcp_identity import resource_uri

# not a setting: the fixed document ceiling leaves room for the transport envelope.
_MAX_LIVE_DOCUMENT_WIRE_BYTES = 16 * 1024 * 1024

ResolveScope = Callable[[], Awaitable[WorkerReadScope]]
ResolveWorker = Callable[[UUID], WorkerReadChannel | None]
RetainPublication = Callable[
    [WorkerReadScope, Callable[[], Awaitable[None]], float], Awaitable[None]
]


@dataclass(frozen=True, repr=False)
class LiveDocument:
    source_id: UUID
    resource_id: str
    uri: str
    source_link: str | None
    fetched_at: int
    title: str
    text: str
    mime_type: str


def _display_link(uri: str | None) -> str | None:
    if not uri or "\\" in uri or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):
        return None
    try:
        parsed = urlsplit(uri)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None:
            return uri
    except ValueError:
        pass
    return None


def _check_publication_size(document: LiveDocument) -> None:
    fields = asdict(document)
    fields["source_id"] = str(document.source_id)
    # MCP sends a JSON value and an escaped copy as text. ASCII escaping
    # bounds the larger of the HTTP and MCP document encodings.
    value = json.dumps(fields, ensure_ascii=True)
    size = len(value)
    if size > _MAX_LIVE_DOCUMENT_WIRE_BYTES or (
        size + len(json.dumps(value)) > _MAX_LIVE_DOCUMENT_WIRE_BYTES
    ):
        raise WorkerReadRefused("unsupported")


async def read_selected_live(
    *,
    resolve: ResolveScope,
    worker: ResolveWorker,
    retain: RetainPublication,
    deadline: float,
) -> LiveDocument:
    """Return to the protected transport. The caller installs its publication barrier."""
    try:
        with private_work():
            async with asyncio.timeout_at(deadline):
                scope = await resolve()
                channel = worker(scope.worker_id)
                if channel is None:
                    raise WorkerReadRefused("unavailable")
                read = await channel.run(scope, "live", require_current=resolve)
                if read.document is None:
                    raise WorkerReadRefused("denied")

                async def validate() -> None:
                    if await resolve() != scope or worker(scope.worker_id) is not channel:
                        raise WorkerReadRefused("denied")

                # The channel's last step rechecked authority; only the route is new.
                if worker(scope.worker_id) is not channel:
                    raise WorkerReadRefused("denied")
                document = LiveDocument(
                    scope.source_id,
                    scope.resource_id,
                    resource_uri(str(scope.source_id), scope.resource_id),
                    _display_link(read.document.source_link),
                    read.fetched_at,
                    read.document.title,
                    read.document.text,
                    read.document.mime_type,
                )
            # Check the wire size after the read and before retaining the publication fence.
            _check_publication_size(document)
            await retain(scope, validate, deadline)
            return document
    except TimeoutError:
        raise WorkerReadRefused("timeout") from None
