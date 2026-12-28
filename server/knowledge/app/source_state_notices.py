"""A source's state notices: one `source.state_changed` to its namespace's webhooks per
move into or out of a failing state, recorded with the state write and sent once it
returned. The rules: `docs/architecture/document-sources.md`, "State notices".
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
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
    """The notice the write of `after` sends, recorded in `after` itself (`noted`, spaced by
    `source_probe_interval_seconds`); None when none is due or not every administrator of
    the namespace reads the source's status."""
    # The webhooks must not learn of a source the namespace's readers do not all see.
    if src.access != NAMESPACE_ACCESS or src.credential_mode not in _NAMESPACE_STATUS_MODES:
        return None
    return noted(
        after,
        utc_now(),
        settings.source_probe_interval_seconds,
        waits_for_person=waits_for_person,
    )


@dataclass(slots=True)
class DueNotice:
    """The notice of the state write that returned inside a `sent_on_exit` block."""

    pending: tuple[KnowledgeSource, Notice] | None = None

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
            self.pending = (src, notice)


@asynccontextmanager
async def sent_on_exit() -> AsyncIterator[DueNotice]:
    """Send the notice the block marked due when it exits, however it exits, a cancelled
    request included (`finish_cleanup`): the stored record already holds it back from every
    later write. Entered before the sources lease, so the send waits for no lease."""
    due = DueNotice()
    try:
        yield due
    finally:
        if due.pending is not None:
            await finish_cleanup(send(*due.pending), name="knowledge.source.notices")


async def send(src: KnowledgeSource, notice: Notice) -> None:
    """One `source.state_changed` for `notice` to the webhooks of the namespace of `src`
    that take it. Never raises (`webhooks.announce`)."""
    change = source_change(
        org=src.org,
        namespace=src.namespace,
        source_id=src.source_id,
        previous=notice.previous,
        state=notice.state,
        at=notice.at,
    )
    await webhooks.announce([("source.state_changed", change)])
