"""A source's state notices: one `source.state_changed` to its namespace's webhooks per
move into or out of a failing state (`server/knowledge/domain/source_notices.py`).

Every write of a source's status records the notice in the detail it writes (`record`),
inside the sources lease, so the record lands in the same version as the status, and
sends the notice once that write returned (`send`): a write that fails sends nothing, and
a retry finds the record and sends no second notice. A source not shared with its
namespace sends none, since a namespace's webhook must not learn it exists.
"""

from __future__ import annotations

from typing import Any

from server.core.datetimes import utc_now
from server.knowledge.domain.source_notices import Notice, noted
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.memory.app import webhooks
from server.memory.domain.webhook_events import source_change
from server.settings import settings


def record(src: KnowledgeSource, after: dict[str, Any]) -> Notice | None:
    """The notice the write of `after` sends, recorded in `after` itself; None for a
    source not shared with its namespace, and when no notice is due. At most one notice
    of a transition per `source_probe_interval_seconds`."""
    if src.access != NAMESPACE_ACCESS:
        return None
    return noted(after, utc_now(), settings.source_probe_interval_seconds)


async def send(src: KnowledgeSource, notice: Notice | None) -> None:
    """One `source.state_changed` to the namespace's webhooks that take it, after the
    state write landed. Never raises (`webhooks.announce`)."""
    if notice is None:
        return
    change = source_change(
        org=src.org,
        namespace=src.namespace,
        source_id=src.source_id,
        previous=notice.previous,
        state=notice.state,
        at=notice.at,
    )
    await webhooks.announce([("source.state_changed", change)])
