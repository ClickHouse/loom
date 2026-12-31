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


class DecisionFilterFields(BaseModel):
    """Decision filters, each ANDed with the others and with the op's own filters."""

    # Only decisions this person owns and that are not `high`; the person is named by a
    # person address (entity:<kind>/<key>, as `owner_address` serves it) or an email a Loom
    # account holds verified, and any other value is a 422. Unset = any owner.
    owner: str | None = Field(default=None, max_length=1024)
    # Only decisions this person made and that are not `high`, in the forms `owner` takes.
    # Unset = any decision maker.
    decision_maker: str | None = Field(default=None, max_length=1024)
    # Only decisions mined from a meeting, chat, email, issue or document while a source of
    # that origin is still read or kept, or `recorded` ones (written by decision.record, or
    # mined from sources that are all gone). Unset = any origin.
    origin: Origin | None = None
    # Only decisions said at or after this time, ISO 8601 with an offset: a decision's
    # valid_at (a mined decision's said time), else when it was written. Unset = no bound.
    since: AwareDatetime | None = None
    # Only decisions said at or before this time, by the date `since` compares; one earlier
    # than `since` is refused (DATE_RANGE_EMPTY). Unset = no bound.
    until: AwareDatetime | None = None


# The fields of `DecisionFilterFields`, each a decision filter.
DECISION_FILTER_FIELDS: Final = tuple(DecisionFilterFields.model_fields)
