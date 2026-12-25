"""The coverage block of a `knowledge.get` answer.

A read by address searches nothing: its one `knowledge` leg counts the documents the
answer holds, and is read partly when the item cap or the reply budget deferred items or
the budget cut a text. A missing address and one the caller cannot read add the same leg,
so the two answers stay equal byte for byte. Items of one kind in one namespace read the
same live source, which the block names once, as read as its least read item. The block
holds no text: leg names, counts and the summary sentence.
"""

from __future__ import annotations

from collections.abc import Iterable

from server.core.read_envelope import SERVED_STATES, Coverage, LegCoverage, present_coverage


def fetch_coverage(
    *,
    found: int,
    deferred: int = 0,
    capped: bool = False,
    paged: bool = False,
    fresh_legs: Iterable[LegCoverage] = (),
    past: Coverage | None = None,
) -> Coverage:
    """The coverage of an answer holding `found` documents: `past`, the past-time block of
    a read at another time, as it is; else the `knowledge` leg, partly searched when items
    were deferred, for the documents one call reads (`capped`, reason `hits`) or the reply
    budget (`bytes`), or the budget cut a text (`paged`, `bytes`), then each live source a
    fresh read of an entity read now (`fresh_legs`, `_merged`), in the summary view.
    Complete exactly when nothing was cut and every live source was searched."""
    if past is not None:
        return past
    cut = deferred > 0 or paged
    leg = LegCoverage(
        leg="knowledge",
        state="partial" if cut else "searched",
        reason=("hits" if capped else "bytes") if cut else None,
        hits=found,
    )
    return present_coverage([leg, *_merged(fresh_legs)], empty=found == 0, view="summary")


def _merged(legs: Iterable[LegCoverage]) -> list[LegCoverage]:
    """`legs` with one entry per name, in the order first met. The entry that fell
    furthest short (`_shortfall`, the first on a tie) stands for its name, with its
    reason, and counts the hits of every entry of the name."""
    held: dict[str, LegCoverage] = {}
    for leg in legs:
        was = held.get(leg.leg)
        if was is None:
            held[leg.leg] = leg
            continue
        lead = leg if _shortfall(leg) > _shortfall(was) else was
        hits = None if was.hits is None and leg.hits is None else (was.hits or 0) + (leg.hits or 0)
        held[leg.leg] = lead.model_copy(update={"hits": hits})
    return list(held.values())


def _shortfall(leg: LegCoverage) -> int:
    """How far `leg` fell short of a whole read: 0 searched, 1 partly, 2 not searched."""
    return (leg.state != "searched") + (leg.state not in SERVED_STATES)


__all__ = ["fetch_coverage"]
