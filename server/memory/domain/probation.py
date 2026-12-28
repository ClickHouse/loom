"""Probation for content nobody endorsed.

A row whose `source_class` is `external` (a tool result, a fetched page, a
document the caller declared as such) may be retrieved and shown as a hit,
but it does not get to *speak* through memory.ask until a second party
stands behind it: a human or process attestation (`verified`). The write an
attacker controls is exactly the one an agent copied from its environment, and
a salient retrieved row can steer the answer. Keeping
it out of the synthesis pool until verified is the cheapest brake that
does not touch the stored vectors.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from server.memory.domain.provenance import SOURCE_CLASSES, fenced_class
from server.memory.domain.trust import attests

# Set while memory.ask fills a pool that holds such rows out, so a figure a search computes
# from many rows for it (the derived aggregate) leaves them out too, and a chunk with no
# live parent is read by the turns it copies (`store.lookups.held_by_copied_turns`).
_HELD: ContextVar[bool] = ContextVar("probation_held", default=False)


def is_probationary(hit: Any) -> bool:
    """Whether the text `hit` shows comes from an `external` row nobody attested. A hit
    whose text repeats other rows (a chunk, a session digest, a current-state observation,
    a fact that shows a set chunk's passage or is served its source passage) is held when
    one of them is such a row (`_repeats_unattested_external`), whatever class it names,
    since a strictest class of `imported` hides an `external` row beside it. Any other
    hit is held when it names `external` and no attestation is live on it (`verified`),
    unless it is a figure computed for memory.ask's pool, which counted no such row
    (`_probation_read`)."""
    repeats = getattr(hit, "_repeats_unattested_external", None)
    if repeats is not None:
        return bool(repeats)
    return (
        str(getattr(hit, "source_class", "") or "") == "external"
        and not bool(getattr(hit, "verified", False))
        and not bool(getattr(hit, "_probation_read", False))
    )


def row_is_probationary(row: Any) -> bool:
    """`is_probationary` for a stored row, whose attestation is its three columns, read
    as the `verified` of a hit is written."""
    return str(getattr(row, "source_class", "") or "") == "external" and not attests(
        getattr(row, "verified_by", ""),
        getattr(row, "verified_sha256", ""),
        getattr(row, "content_sha256", ""),
    )


def read_row_is_probationary(row: Mapping[str, Any]) -> bool:
    """`is_probationary` for a fact row a read returns as a mapping, whose attestation is
    the `verified` flag the read computed and whose class is the one its hit names
    (`fenced_class`)."""
    return fenced_class(str(row.get("source_class") or "")) == "external" and not bool(
        int(row.get("verified") or 0)
    )


# The class of the turns `turn_is_probationary` holds among those that stand behind no
# memory: what a statement on evidence rows, or on batches still waiting for extraction,
# leaves out when it is handed the hold.
HELD_TURN_CLASS = "external"
# The turns it keeps, as a predicate over the `source_class` column of a statement on
# evidence rows.
UNHELD_TURN_SQL = f"source_class != '{HELD_TURN_CLASS}'"


def turn_is_probationary(stored: str, *, behind_external: bool = False) -> bool:
    """`is_probationary` for text read from an evidence row, by the class that row stores:
    a raw turn memory.ask reads beside its memories, and the source passage a hit is served
    in place of its text. No attestation covers an evidence row, so a turn that stores
    `external` is held, and so is one that stores no class Loom knows (`SOURCE_CLASSES`)
    when the memory it stands behind is `external` (`behind_external`): the hit it is shown
    under names that class, whose attestation binds the memory's own text and not the
    turn's, or the row it is linked to stores it with no attestation. The reads of turns
    that stand behind no memory (the turns that hold a value a count question names, the
    dated turns and the batches still waiting for extraction, read by the class the batch
    declared) hold `HELD_TURN_CLASS` inside their statements."""
    return stored == HELD_TURN_CLASS or (behind_external and stored not in SOURCE_CLASSES)


def exclude_unverified_external[H](hits: list[H]) -> tuple[list[H], int]:
    """Hits allowed into synthesis, and how many were held back."""
    kept = [h for h in hits if not is_probationary(h)]
    return kept, len(hits) - len(kept)


@contextmanager
def holding_out(on: bool) -> Iterator[None]:
    """Run the block as the reads of a pool that holds probationary rows out when `on`."""
    token = _HELD.set(on)
    try:
        yield
    finally:
        _HELD.reset(token)


def held_out() -> bool:
    """Whether the reads running now fill a pool that holds probationary rows out."""
    return _HELD.get()


# Ranking term: how much a row's provenance moves its score
# when memory_search_trust_weight > 0. Asserted / observed content and an
# attestation lift; imported content sits slightly below; declared-external
# content sinks one unit. Everything else (extracted, derived, unknown) is 0.
TRUST_CLASS_SQL = (
    "multiIf(e.source_class = 'external', -1.0, "
    "e.source_class = 'imported', -0.25, "
    "e.source_class IN ('asserted', 'observed'), 0.5, 0.0)"
)


def trust_boost_sql(weight: float, params: dict[str, Any]) -> str:
    """SQL term for the rank expression; '0.0' when the lever is off so every
    search mode stays a strict no-op at the default."""
    if not weight or weight <= 0:
        return "0.0"
    params["trust_w"] = float(weight)
    return f"{{trust_w:Float32}} * ({TRUST_CLASS_SQL} + toFloat32(e.verified))"
