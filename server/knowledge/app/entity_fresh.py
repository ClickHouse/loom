"""A fresh read of an entity: the live operation its kind binds, called once with the
entity's key through the live broker, under the caller's live reach, until the fetch's
fresh deadline (`fresh_reads.fresh_deadline`) and never from the cache. It answers the
rows the operation read (`Fresh.rows`), or why it read none (a `FreshUnavailableReason`),
and the coverage leg of the read.

The binding's live source is registered in the namespace that holds the record. The
call runs only where the caller's reach holds a reader's role there and the operation's
audience admits the caller; under delegation or an audience that reach is the effective
one (`broker.request_reach`), never the token's own. The registry is read only once that
role is known, so a refusal says nothing of the source. The leg's `live.leg` audit row,
which names the source, its credential mode and the entity's address, is the read's one
record: the rows are stored nowhere. A binding whose source or operation is gone, or
whose operation refuses the key before the call starts, answers `no_binding`, as a record
of a kind that binds none does; a registry that cannot be read, and a call the engine
refuses once started (an estimate over the operation's cost ceiling), answer
`unavailable`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Final

from server.core.datetimes import utc_now
from server.core.fresh import Fresh, FreshUnavailableReason
from server.core.read_envelope import LEG_CHARS, LegCoverage, LegState
from server.live.app import broker, fresh
from server.live.app.reach import LiveReach
from server.live.domain.model import LegResult
from server.memory.app.entity_read import Served

log = logging.getLogger(__name__)

# The coverage leg of a record whose kind binds no live operation.
_UNBOUND: Final = LegCoverage(leg="live", state="skipped", reason="not_configured")
# The leg states that hold the rows the operation read; `cut_off` holds them when the
# engine stopped at its own bound (a deadline leaves no table).
_ANSWERED: Final = frozenset({"searched", "partial", "cut_off"})


@dataclass(frozen=True, slots=True)
class EntityFresh:
    """What a fresh read of an entity answered: the rows in `fresh`, or why none were
    read in `unavailable`, and its coverage leg."""

    fresh: Fresh | None
    unavailable: FreshUnavailableReason | None
    leg: LegCoverage

    @property
    def outcome(self) -> str:
        """The label `loom.fetch.fresh_total` counts the read by: `ok` when the operation
        answered, else why it was not read."""
        return "ok" if self.fresh is not None else str(self.unavailable)


async def run_entity_fresh(
    org: str, served: Served, reach: LiveReach, *, deadline: float
) -> EntityFresh:
    """The live operation the kind of `served`'s record binds, called with its key for the
    caller `reach` names until the monotonic `deadline`. Raises nothing but the caller's
    own cancellation."""
    call, record = served.live, served.record
    if call is None:
        return EntityFresh(None, "no_binding", _UNBOUND)
    name = _leg_name(record.namespace, call.registration)
    # A reach that cannot be read answers `unavailable` whatever its org, as a leg's does.
    admitted = (
        await reach.admits(record.namespace) if reach.unreadable or reach.org == org else False
    )
    if admitted is None:
        return _missed(name, "unavailable", "unavailable", "reach_unverified")
    if not admitted:
        return _missed(name, "not_permitted", "skipped", "not_permitted")
    try:
        leg = await broker.operation_leg(
            org,
            record.namespace,
            call.registration,
            call.operation,
            call.params,
            leg_id=f"fresh:{record.kind}",
            max_age_s=0,
            locator=record.address,
        )
    except LookupError:
        return _missed(name, "no_binding", "skipped", "not_configured")
    except Exception as e:  # noqa: BLE001 — a registry that cannot be read fails the fresh read, never the fetch
        log.warning("entity fresh read: the live source could not be read: %s", type(e).__name__)
        return _missed(name, "unavailable", "unavailable", None)
    if isinstance(leg, LegResult):
        if leg.state == "refused":
            # Not started: the operation refuses the key, so it reads no record of this kind.
            return _missed(name, "no_binding", "refused", leg.reason)
        return _answer(name, leg)
    [result] = await broker.run([leg], deadline, reach)
    return _answer(name, result)


def _leg_name(namespace: str, registration: str) -> str:
    """`live:<namespace>/<registration>`, the namespace cut from the left to fit the leg
    name's bound, as a search names a live leg it qualifies."""
    room = LEG_CHARS - len("live:/") - len(registration)
    return f"live:{namespace[-room:] if room > 0 else ''}/{registration}"[:LEG_CHARS]


def _answer(name: str, r: LegResult) -> EntityFresh:
    """The answer of a call that ended `r`: its rows, one object per row keyed by column,
    cut when the leg read fewer than the operation answered; else why it read none."""
    ms = r.stats.elapsed_ms if r.stats is not None else None
    if r.table is not None and r.state in _ANSWERED:
        columns = [column for column, _ in r.table.columns]
        rows = [dict(zip(columns, row, strict=True)) for row in r.table.rows]
        got = Fresh(
            read_at=r.as_of or utc_now(),
            changed=False,
            state="present" if rows else "unknown",
            rows=rows,
            rows_cut=r.state != "searched" or r.table.total > len(rows),
        )
        return EntityFresh(
            got, None, LegCoverage(leg=name, state=r.state, reason=r.reason, hits=len(rows), ms=ms)
        )
    reason = fresh.unavailable_of(r).reason
    if reason == "not_permitted":
        return _missed(name, reason, "skipped", "not_permitted")
    leg = LegCoverage(
        leg=name, state=r.state, reason=r.reason, ms=ms, retry_after_s=r.retry_after_s
    )
    return EntityFresh(None, reason, leg)


def _missed(
    name: str, why: FreshUnavailableReason, state: LegState, reason: str | None
) -> EntityFresh:
    return EntityFresh(None, why, LegCoverage(leg=name, state=state, reason=reason))
