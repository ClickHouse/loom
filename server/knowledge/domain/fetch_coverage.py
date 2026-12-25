"""The coverage block of a `knowledge.get` answer.

A read by address searches nothing: its one `knowledge` leg counts the documents the
answer holds, and is read partly when the reply budget cut a text or deferred items. A
missing address and one the caller cannot read add the same leg, so the two answers stay
equal byte for byte. The block holds no text: leg names, counts and the summary sentence.
"""

from __future__ import annotations

from collections.abc import Iterable

from server.core.read_envelope import Coverage, LegCoverage, present_coverage


def fetch_coverage(
    *,
    found: int,
    deferred: int = 0,
    paged: bool = False,
    fresh_legs: Iterable[LegCoverage] = (),
    past: Coverage | None = None,
) -> Coverage:
    """The coverage of an answer holding `found` documents: `past`, the past-time block of
    a read at another time, as it is; else the `knowledge` leg, partly searched (`bytes`)
    when the budget deferred items or cut a text (`paged`), then each live source a fresh
    read of an entity read now (`fresh_legs`), in the summary view. Complete exactly when
    nothing was cut and every live source was searched."""
    if past is not None:
        return past
    cut = deferred > 0 or paged
    leg = LegCoverage(
        leg="knowledge",
        state="partial" if cut else "searched",
        reason="bytes" if cut else None,
        hits=found,
    )
    return present_coverage([leg, *fresh_legs], empty=found == 0, view="summary")


__all__ = ["fetch_coverage"]
