"""The coverage of a memory or record read of the present: `memory.get`,
`memory.get_by_id`, `memory.list`, `memory.history`, `memory.record.query` and
`memory.record.history`. A read at another time answers the past-time block instead."""

from __future__ import annotations

from server.auth import reach
from server.core.read_envelope import Coverage, LegCoverage, audience_marked, present_coverage


def present_read_coverage(hits: int, *, empty: bool | None = None) -> Coverage:
    """The coverage of a read of the present that served `hits` rows (`empty`: the answer
    holds nothing, by default when `hits` is 0), in the summary view: its one `memory`
    leg, read partly when the request's audience cut a namespace it would have read, and
    the namespaces the request withheld for their default label (`reach.withheld_counts`).
    A row the caller cannot read is counted nowhere."""
    leg = LegCoverage(leg="memory", state="searched", hits=hits)
    return present_coverage(
        [audience_marked(leg, reach.audience_cut())],
        withheld=reach.withheld_counts(),
        empty=hits == 0 if empty is None else empty,
        view="summary",
        narrowed=reach.narrowed(),
    )


__all__ = ["present_read_coverage"]
