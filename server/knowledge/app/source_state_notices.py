"""A source's state notices: one `source.state_changed` to its namespace's webhooks per
move into or out of a failing state (`server/knowledge/domain/source_state_notices.py`).

The writes that end a turn or edit a source's status (a native turn's state write, a worker
source's commit, `sources.edit_sync_detail`) record the notice in the detail they write,
inside the sources lease, so the record lands in the same version as the status
(`Notices.recorded`), and send it once that write returned, outside the lease
(`sent_on_exit`). A write that raises sends nothing: if it landed anyway, its record holds
the move back from the retry and that move is lost; if it did not, the retry records the
move and sends it. Once the write returned, the notice is sent whatever ends the call after
it, a cancellation included, since the stored record holds it back from every later write.
Delivery is at most once: that lost move, or an announcement whose outbox insert fails,
loses its notice, and the source's next move sends the next one. A status another write
sets is sent by the next of these writes, which compares with the record. Only a source
whose status every administrator of its namespace reads sends (`record`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

from server.core.datetimes import utc_now
from server.core.shielded import finish_cleanup
from server.knowledge.domain.source_state_notices import Notice, noted
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.memory.app import webhooks
from server.memory.domain.webhook_events import source_change
from server.settings import settings

# The modes whose status `knowledge.source.list` shows every administrator of the
# namespace: a connected source's is its owner's, a crawl source's a current operator's,
# and a mode a later build writes is that build's to show.
_NAMESPACE_STATUS_MODES = frozenset({"shared", "worker"})


def record(
    src: KnowledgeSource, after: dict[str, Any], *, waits_for_person: bool = False
) -> Notice | None:
    """The notice the write of `after` sends, recorded in `after` itself; None when no
    notice is due, and for a source whose status not every administrator of its namespace
    reads. Only a shared or worker source shared with its namespace sends: the webhooks
    must not learn of a source its readers do not all see. At most one notice of a
    transition per `source_probe_interval_seconds`, unless `after` starts no turn until a
    person acts (`waits_for_person`)."""
    if src.access != NAMESPACE_ACCESS or src.credential_mode not in _NAMESPACE_STATUS_MODES:
        return None
    return noted(
        after,
        utc_now(),
        settings.source_probe_interval_seconds,
        waits_for_person=waits_for_person,
    )


@dataclass(slots=True)
class Notices:
    """The notices of the state writes that returned inside a `sent_on_exit` block."""

    due: list[tuple[KnowledgeSource, Notice]] = field(default_factory=list)

    @contextmanager
    def recorded(
        self, src: KnowledgeSource, after: dict[str, Any], *, waits_for_person: bool = False
    ) -> Iterator[None]:
        """Around the write of `after`: record its notice in `after` before it (`record`)
        and mark the notice due once the write returned. A write that raises leaves
        nothing due."""
        notice = record(src, after, waits_for_person=waits_for_person)
        yield
        if notice is not None:
            self.due.append((src, notice))


@asynccontextmanager
async def sent_on_exit() -> AsyncIterator[Notices]:
    """Send the notices the block marked due when it exits, however it exits: a step that
    fails after the write returned (a lease release, a later check) must not lose a notice
    the stored record already holds back, and a cancelled request, which anyio cancels
    again at every await, still finishes the send (`finish_cleanup`). Entered before the
    sources lease, so the send waits for no lease."""
    notices = Notices()
    try:
        yield notices
    finally:
        if notices.due:
            await finish_cleanup(send(notices.due), name="knowledge.source.notices")


async def send(due: Sequence[tuple[KnowledgeSource, Notice]]) -> None:
    """One `source.state_changed` for each notice of `due` to its namespace's webhooks
    that take it, in one announcement. Never raises (`webhooks.announce`)."""
    await webhooks.announce(
        [
            (
                "source.state_changed",
                source_change(
                    org=src.org,
                    namespace=src.namespace,
                    source_id=src.source_id,
                    previous=n.previous,
                    state=n.state,
                    at=n.at,
                ),
            )
            for src, n in due
        ]
    )
