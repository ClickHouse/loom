"""A source's state notices: one `source.state_changed` to its namespace's webhooks per
move into or out of a failing state (`server/knowledge/domain/source_notices.py`).

The writes that end a turn or edit a source's status (a native turn's state write, a worker
source's commit, `sources.edit_sync_detail`) record the notice in the detail they write,
inside the sources lease, so the record lands in the same version as the status
(`Notices.recorded`), and send it once that write returned, outside the lease
(`sent_on_exit`). A write that raises sends nothing, and a retry finds the record and sends
no second notice. Once the write returned, the notice is sent whatever ends the call after
it: the stored record holds it back from every later write. Delivery is at most once: an
announcement whose outbox insert fails, or a write that landed although its call raised,
loses that notice, and the source's next move sends the next one. A status another write
sets is sent by the next of these writes, which compares with the record. A source not
shared with its namespace sends none, since a namespace's webhook must not learn it exists.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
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


@dataclass(slots=True)
class Notices:
    """The notices of the state writes that returned inside a `sent_on_exit` block."""

    due: list[tuple[KnowledgeSource, Notice]] = field(default_factory=list)

    @contextmanager
    def recorded(self, src: KnowledgeSource, after: dict[str, Any]) -> Iterator[None]:
        """Around the write of `after`: record its notice in `after` before it (`record`)
        and mark the notice due once the write returned. A write that raises leaves
        nothing due."""
        notice = record(src, after)
        yield
        if notice is not None:
            self.due.append((src, notice))


@asynccontextmanager
async def sent_on_exit() -> AsyncIterator[Notices]:
    """Send each notice the block marked due when it exits, however it exits: a step
    that fails after the write returned (a lease release, a later check, a cancellation)
    must not lose a notice the stored record already holds back. Entered before the
    sources lease, so the send waits for no lease."""
    notices = Notices()
    try:
        yield notices
    finally:
        for src, notice in notices.due:
            await send(src, notice)


async def send(src: KnowledgeSource, notice: Notice) -> None:
    """One `source.state_changed` to the namespace's webhooks that take it. Never raises
    (`webhooks.announce`)."""
    change = source_change(
        org=src.org,
        namespace=src.namespace,
        source_id=src.source_id,
        previous=notice.previous,
        state=notice.state,
        at=notice.at,
    )
    await webhooks.announce([("source.state_changed", change)])
