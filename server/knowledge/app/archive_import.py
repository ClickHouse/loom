"""Archive imports of chat sources (docs/architecture/document-sources.md#archive-import):
the fleet gate every writer of an import job passes first."""

from __future__ import annotations

from server.auth import machines
from server.core import ch
from server.core.errors import OverloadedError
from server.knowledge.domain.archive_jobs import ARCHIVE_IMPORT_MIGRATION


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live process runs the archive import table's
    migration (docs/architecture/rolling-upgrades.md): a build before it would sweep an
    open job's upload parts and retire an imported copy the chat API no longer returns. An
    unread fleet refuses too."""
    if not await machines.fleet_at(ch.get_client(), ARCHIVE_IMPORT_MIGRATION):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )
