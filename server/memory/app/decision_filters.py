"""A decision read's filter fields resolved into the filter its statements apply
(`server/memory/domain/decision_filters.py`): `owner` and `decision_maker`, each a person
address or an email, become the people tags of that person's keys; `origin` stays as sent;
`since` and `until` become the window. A person filter of any other form is refused before
anything is read, by its form alone, so the refusal says nothing about any person.

A list with a decision filter lists decisions only: one sent with no `memory_type` is
narrowed to `decision` and says so in `applied`, and one with another type is refused."""

from __future__ import annotations

from server.core.errors import ValidationError
from server.core.read_envelope import Applied
from server.knowledge.domain.date_range import date_range
from server.memory.api.models_decision_filters import (
    DECISION_FILTER_FIELDS,
    DecisionFilterFields,
)
from server.memory.domain.decision_filters import (
    PERSON_FIELDS,
    DecisionFilter,
    filter_of,
    person_form,
)


def asked(input: DecisionFilterFields) -> bool:
    """Whether `input` sends any decision filter."""
    return any(getattr(input, name) is not None for name in DECISION_FILTER_FIELDS)


def decisions_only(input: DecisionFilterFields, memory_type: str | None) -> Applied | None:
    """The `applied` entry of a list whose decision filter narrowed it to decisions: with
    a filter and no `memory_type`, `memory_type` served as `decision`. None when no filter
    is sent, or `memory_type` is already `decision`. ValidationError
    `decision_filters_need_decisions` for a filter beside another memory type."""
    if not asked(input) or memory_type == "decision":
        return None
    if memory_type:
        raise ValidationError(
            f"the decision filters list decisions only, not memory_type {memory_type!r}: "
            "leave memory_type out or send decision",
            reason="decision_filters_need_decisions",
            field="memory_type",
        )
    return Applied(
        field="memory_type", requested=None, served="decision", reason="decision_filters"
    )


def refuse_person_forms(input: DecisionFilterFields) -> None:
    """ValidationError `person_filter_format`, naming the field and both forms it takes, for
    a person filter that is neither a person address nor an email."""
    for name in PERSON_FIELDS:
        value = getattr(input, name)
        if value is not None and person_form(value) is None:
            raise ValidationError(
                f"`{name}` takes a person address (entity:<kind>/<key>) or an email, not a "
                "name: send the person's address or one of their emails",
                reason="person_filter_format",
                field=name,
            )


async def person_keys(org: str, value: str) -> tuple[str, ...]:
    """The person keys a people filter by `value`, a person address or an email, matches:
    those a decision's people tags carry for that person. No identity lookup links an
    address or an email to person keys here, and no decision writer stores any, so every
    person reads as one with no decisions."""
    return ()


async def resolve_filters(org: str, input: DecisionFilterFields) -> DecisionFilter | None:
    """The filter `input`'s decision fields ask for; None when it sends none. Refuses a
    person filter of another form (`refuse_person_forms`) and `until` earlier than `since`
    (DATE_RANGE_EMPTY) before any read. A person who resolves to no keys filters to no
    decision, as one with none does."""
    refuse_person_forms(input)
    window = date_range(input.since, input.until)
    people = {
        name: await person_keys(org, value)
        for name in PERSON_FIELDS
        if (value := getattr(input, name)) is not None
    }
    return filter_of(people, input.origin or "", window)
