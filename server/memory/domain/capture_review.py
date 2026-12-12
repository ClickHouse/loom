"""Which proposals are session memories waiting for their writer's review (captures).

A capture is a proposal the session capture extracted: `source_class` `extracted` and a
session id. Rule (c) of `memory.proposal_decide` (a writer keeps or drops the session
memories it wrote, in a namespace that is its own) and the `mine` listing reach captures
only, never the namespace-wide proposals another rule holds for a person. `source_class`
is server-stamped and both terms are columns, so the SQL twin scans no array."""

from __future__ import annotations

from typing import Any

from server.memory.domain.proposal_review import row_field

# Holds no `{` or `}`: concatenate it into a statement, never bind it as a parameter.
CAPTURE_SQL = "(source_class = 'extracted' AND session_id != '-')"

# The rejection reasons the expiry rule writes on a capture left waiting: past its time
# (`expired`) or past the writer's cap (`backlog`). Neither is the writer's decision, so
# a text dropped for either is proposed again when a later session says it.
EXPIRED = "expired"
BACKLOG = "backlog"
NOT_DECIDED_REASONS = (EXPIRED, BACKLOG)


def is_capture(row: Any) -> bool:
    """The Python twin of `CAPTURE_SQL`, for a row object or a mapping."""
    session = str(row_field(row, "session_id") or "-")
    return row_field(row, "source_class") == "extracted" and session != "-"
