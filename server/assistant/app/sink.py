"""The sink check of an answer's tool results (`server.assistant.domain.sink`) for the
audience the answer goes to: an item whose namespace decides is checked against what the
audience reads (`reach.audience_allows`), once per result. An audience reach that cannot
be read ends the answer as a failed tool does, so nothing unchecked reaches the model. A
withheld result is counted by label and logged by op, count and audience kind; neither
names a namespace, a ref or a principal."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Any

from server.assistant.domain import sink
from server.auth import audience_label, reach
from server.core.errors import AssistantUpstreamError
from server.observability import metrics

log = logging.getLogger(__name__)


def destination_of(audience: reach.Audience) -> sink.Destination:
    """`audience` as the sink checks it: its kind, the echo a read for it carries, and the
    label such a read gives a namespace the audience reads (`audience_label.audience_target`)."""
    return sink.Destination(
        audience.kind, audience.echo() or "", audience_label.audience_target(audience) or ""
    )


async def withheld_items(
    org: str,
    op: str,
    ifc: Mapping[str, Any] | None,
    echoed: Any,
    audience: reach.Audience,
    *,
    content_op: bool,
    refined: AbstractSet[str] = frozenset(),
    admitted: AbstractSet[tuple[str, str]] = frozenset(),
) -> sink.SinkCheck:
    """What a result of `op` labelled `ifc` that echoed `echoed` holds that `audience`
    may not read (`sink.check`); `refined`: the namespaces whose `labelled` label its
    read refined for the audience (`audience_label.watch_refined_labelled`); `admitted`:
    the items it served from a copy it admitted for the audience (`watch_admitted_items`). A
    result not read for the audience (`sink.unechoed`) is withheld whole before any reach is
    read. Raises `AssistantUpstreamError` (`tool_failed`) when what the audience reads
    cannot be read."""
    destination = destination_of(audience)
    allowed: frozenset[str] = frozenset()
    if not sink.unechoed(echoed, destination, content_op=content_op) and (
        pending := sink.pending(ifc, destination)
    ):
        try:
            allowed = await reach.audience_allows(org, pending, audience)
        except Exception as e:  # an unread reach ends the answer: no result goes unchecked
            raise AssistantUpstreamError(
                "an assistant tool failed or was refused", reason="tool_failed"
            ) from e
    found = sink.check(
        ifc,
        echoed,
        destination,
        content_op=content_op,
        allowed=allowed,
        refined=refined,
        admitted=admitted,
    )
    if found.withheld:
        metrics.record_assistant_sink_withheld(found.labels)
        log.info(
            "assistant tool result withheld for the audience: %s, %d item(s), audience %s",
            op,
            found.withheld,
            audience.kind,
        )
    return found


__all__ = ["destination_of", "withheld_items"]
