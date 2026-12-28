"""The coverage of a memory or record read of the present: `memory.get`,
`memory.get_by_id`, `memory.list`, `memory.history`, `memory.record.query` and
`memory.record.history`. A read at another time answers the past-time block instead."""

from __future__ import annotations

from server.auth import reach
from server.core.read_envelope import Coverage, LegCoverage, audience_marked, present_coverage
from server.knowledge.app.coverage_tally import Tally


def present_read_coverage(
    hits: int, *, empty: bool | None = None, tally: Tally | None = None, lost: bool = False
) -> Coverage:
    """The coverage of a read of the present that served `hits` rows (`empty`: the answer
    holds nothing, by default when `hits` is 0), in the summary view: its one `memory`
    leg, read partly when the request's audience cut a namespace it would have read, and
    the namespaces the request withheld for their default label (`reach.withheld_counts`).
    A read for an audience that counted what the audience cost it into `tally` (the record
    reads) adds its counts, and its leg reads partly instead when part of that went
    uncounted or the audience cost it rows no count covers (`lost`). A row the caller
    cannot read is counted nowhere."""
    leg = LegCoverage(leg="memory", state="searched", hits=hits)
    if tally is None:
        cut, withheld = reach.audience_cut(), reach.withheld_counts()
    else:
        cut, withheld = lost or tally.audience_uncounted, tally.counts() | reach.withheld_counts()
    return present_coverage(
        [audience_marked(leg, cut)],
        withheld=withheld,
        empty=hits == 0 if empty is None else empty,
        view="summary",
        narrowed=reach.narrowed(),
    )


def id_read_coverage(found: bool) -> Coverage:
    """The coverage of a read of the present addressed by an org-wide id
    (`memory.get_by_id`): its one `memory` leg searched, counting the row it `found`, with
    no mark of what the request's audience cut. The id's holders are judged under the
    audience (`authz.row_reach`), so a mark would tell a row held where the audience does
    not read from an id nothing holds, and the two answer alike."""
    leg = LegCoverage(leg="memory", state="searched", hits=int(found))
    return present_coverage([leg], empty=not found, view="summary")


__all__ = ["id_read_coverage", "present_read_coverage"]
