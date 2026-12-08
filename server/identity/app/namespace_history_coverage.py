"""namespace.history_coverage: what a read of a namespace at another time can answer for.

The answer states what holds for the whole namespace, as the coverage block of a read of
memory at the same scope and time states it; a gap one key or one page decides is on
that read alone. It is gathered by the memory plane with no key, value or row read
(`server.memory.app.past_time.scope_coverage`), and it names every kind of content
with the level a read of the past reconstructs it at (`server.core.past_time.KIND_LEVELS`).
A period answers the block of each end and the counts `memory.changes` gives for it.

The op writes nothing: no receipt, no exposure-ledger row (it names no key) and no
usage event. A kind that becomes reconstructible changes its `KIND_LEVELS` entry, and
where its history starts is read here.
"""

from __future__ import annotations

from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.core.past_time import Instants, record_bound_ns, resolve_instants
from server.identity.api.models import (
    NamespaceHistoryCoverageInput,
    NamespaceHistoryCoverageOutput,
)
from server.memory.app import past_time
from server.memory.app.changes import period_bounds
from server.observability.budget_shape import note_budget_shape


def _asked(input: NamespaceHistoryCoverageInput) -> tuple[Instants, Instants | None]:
    """The instants of the request, and those of the period's start when it names a
    period. A request names one instant or one period; neither is the instant now."""
    now = utc_now()
    if input.since is None:
        if input.until is not None:
            raise ValidationError(
                "until ends a period and needs since; send since with it, or known_as_of "
                "for one instant"
            )
        instants = resolve_instants(known_as_of=input.known_as_of, as_of=input.as_of, now=now)
        return instants or Instants("record", record_bound_ns(now), record_defaulted=True), None
    if input.known_as_of is not None or input.as_of is not None:
        raise ValidationError(
            "since names a period and known_as_of or as_of an instant; send the period "
            "(since, until) or the instant, not both"
        )
    _, end = period_bounds(input.since, input.until, now)
    return end, resolve_instants(known_as_of=input.since, now=now)


async def handle_namespace_history_coverage(
    input: NamespaceHistoryCoverageInput,
) -> NamespaceHistoryCoverageOutput:
    """The coverage of the instant asked, or of the two ends of the period with the
    period's change counts. Under the Postgres authority the read first waits at the
    delivery barrier or answers 503; a store or an erasure ledger that fails fails the
    request."""
    instants, since = _asked(input)
    if since is not None:
        note_budget_shape("period")
    read = await past_time.scope_coverage(input.org, input.namespace, instants, since=since)
    return NamespaceHistoryCoverageOutput(
        coverage=read.at, coverage_start=read.start, changes=read.changes
    )
