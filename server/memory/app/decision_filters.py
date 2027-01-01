"""A decision read's filter fields resolved into the filter its statements apply
(`server/memory/domain/decision_filters.py`): `owner` and `decision_maker` become the
people tags of the person's keys, `origin` stays as sent, and `since` and `until` become
the window, refused when `until` is earlier than `since`.

A person filter is checked on its value's form alone before anything is read, so its
refusal says nothing about any person: a person address or an email, never a name. The
person is then identified by the caller's own reach (`person_identity`): one Loom cannot
identify keeps no decision, as one who owns or made none does, so the two answer alike.

A list with a decision filter lists decisions only: one sent with no `memory_type` is
narrowed to `decision` and says so in `applied`, and one with another type is refused."""

from __future__ import annotations

import asyncio
from typing import Final

from server.core.errors import ValidationError
from server.core.read_envelope import Applied
from server.knowledge.domain.date_range import date_range
from server.memory.api.models_decision_filters import DECISION_FILTER_FIELDS, DecisionFilterFields
from server.memory.app import person_identity
from server.memory.domain.decision_filters import DecisionFilter, filter_of, person_form
from server.memory.domain.decision_people import key_tags
from server.memory.domain.decision_schema import MAKER_TAG, OWNER_TAG

# The filters that name a person, each with the people tag prefix it matches.
_PERSON_FILTERS: Final = {"owner": OWNER_TAG, "decision_maker": MAKER_TAG}


def asked(input: DecisionFilterFields) -> bool:
    """Whether `input` sends any decision filter."""
    return any(getattr(input, name) is not None for name in DECISION_FILTER_FIELDS)


def names_person(input: DecisionFilterFields) -> bool:
    """Whether `input` sends a filter that names a person, whoever it resolves to."""
    return any(getattr(input, name) is not None for name in _PERSON_FILTERS)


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


def check_people(input: DecisionFilterFields) -> None:
    """ValidationError `person_filter_format` for a person filter whose value is neither a
    person address nor an email, naming both forms; nothing is read."""
    for name in _PERSON_FILTERS:
        value = getattr(input, name)
        if value is not None and person_form(value) is None:
            raise ValidationError(
                f"{name} takes a person address (entity:<kind>/<key>) or an email, not a "
                "name. A decision row serves owner_address and decision_maker_address, and "
                "knowledge.get of a discussion serves each participant's person.",
                reason="person_filter_format",
                field=name,
            )


async def resolve_filters(org: str, input: DecisionFilterFields) -> DecisionFilter | None:
    """The filter `input`'s decision fields ask for; None when it sends none. Each person
    filter is one tag group: the people tags of the keys the caller's reach identifies the
    person by, none for a person it does not identify. Refuses before any read:
    `person_filter_format` for a person filter of another form (`check_people`), and
    DATE_RANGE_EMPTY for `until` earlier than `since`. Raises when the person cannot be
    looked up: an empty page would read as a person who owns nothing."""
    check_people(input)
    window = date_range(input.since, input.until)
    sent = [(tag, v) for name, tag in _PERSON_FILTERS.items() if (v := getattr(input, name))]
    keys = await asyncio.gather(*(_person_keys(org, value) for _, value in sent))
    groups = [key_tags(found, (tag,)) for (tag, _), found in zip(sent, keys, strict=True)]
    return filter_of(groups, input.origin or "", window)


async def _person_keys(org: str, value: str) -> tuple[str, ...]:
    """The person keys of `value`, a person address or an email (`person_identity.
    identity_of`): the keys a filter by the address matches for the caller, or those of
    every spelling an account, active or not, holds verified beside the email; none for a
    person neither identifies. Raises when the lookup fails."""
    identity = await person_identity.identity_of(org, value.strip(), include_inactive=True)
    return identity.keys if identity is not None else ()


__all__ = ["asked", "check_people", "decisions_only", "names_person", "resolve_filters"]
