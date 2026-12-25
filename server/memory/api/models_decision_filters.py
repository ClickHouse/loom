"""The decision filter fields `decision.precedents` and `memory.list` take: who owns or
made a decision, where it came from and when it was said. Handler:
server/memory/app/decision_filters.py.

Its own module, imported by `models_decision` and `models_crud` alike: `models_decision`
imports the knowledge models, which import `models_crud`.
"""

from __future__ import annotations

from typing import Final

from pydantic import AwareDatetime, BaseModel, Field

from server.memory.api.models_trust import Origin

# The longest person filter value: an email's bound, which holds a person address too.
PERSON_FILTER_CHARS: Final = 320


class DecisionFilterFields(BaseModel):
    """Decision filters, each ANDed with the others and with the op's own filters."""

    # Only decisions this person owns: a person address (entity:<kind>/<key>) or an email;
    # a plain name is refused (reason person_filter_format). Unset = any owner.
    owner: str | None = Field(default=None, min_length=1, max_length=PERSON_FILTER_CHARS)
    # Only decisions this person made, in the forms `owner` takes. Unset = any decision
    # maker.
    decision_maker: str | None = Field(default=None, min_length=1, max_length=PERSON_FILTER_CHARS)
    # Only decisions mined from a meeting, chat, email, issue or document through a source
    # still read or kept, or `recorded` ones (written by decision.record, or mined from
    # sources that are all gone). Unset = any origin.
    origin: Origin | None = None
    # Only decisions said at or after this time, ISO 8601 with an offset: a decision's
    # valid_at (a mined decision's said time), else when it was written. Unset = no bound.
    since: AwareDatetime | None = None
    # Only decisions said at or before this time, by the date `since` compares; one earlier
    # than `since` is refused (DATE_RANGE_EMPTY). Unset = no bound.
    until: AwareDatetime | None = None


# The fields of `DecisionFilterFields`, each a decision filter.
DECISION_FILTER_FIELDS: Final = tuple(DecisionFilterFields.model_fields)
