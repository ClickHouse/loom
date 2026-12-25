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

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from server.memory.domain.trust import attests

# Set while memory.ask fills a pool that holds such rows out, so a figure a search computes
# from many rows for it (the derived aggregate) leaves them out too.
_HELD: ContextVar[bool] = ContextVar("probation_held", default=False)


def is_probationary(hit: Any) -> bool:
    """Whether `hit` names `external` and no attestation stands behind the text it shows:
    its row's (`verified`), or, for a chunk, a fact hit that shows a copied chunk's passage
    and a session digest, that of the memories its text repeats (the private
    `_text_attested`); a figure computed for memory.ask's pool, which counted no such row
    (`_probation_read`), is kept."""
    if str(getattr(hit, "source_class", "") or "") != "external":
        return False
    shown = getattr(hit, "_text_attested", None)
    if shown is not None:
        return not shown
    return not bool(getattr(hit, "verified", False)) and not bool(
        getattr(hit, "_probation_read", False)
    )


def row_is_probationary(row: Any) -> bool:
    """`is_probationary` for a stored row, whose attestation is its three columns, read
    as the `verified` of a hit is written."""
    return str(getattr(row, "source_class", "") or "") == "external" and not attests(
        getattr(row, "verified_by", ""),
        getattr(row, "verified_sha256", ""),
        getattr(row, "content_sha256", ""),
    )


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
