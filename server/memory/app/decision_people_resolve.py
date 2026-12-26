"""Who a decision's people fields name: linked by person keys when written, served as each
reader's own person address when read (docs/features/tasks-and-decisions.md, "Who
decided, who owns it").

`identify_sent` keys a value a caller sent only when it names a person verifiably: an email
an account holds verified (`person_identity.identify_principal`), or a person address whose
record the caller reads (`person_identity.keys_of_address`). The person is stored under
the display name of their person record as the caller reads it, not the email or address
sent, which stands only when no readable record names them. Any other text, an email no
account holds verified included, stays a name with no keys, so no caller links a decision
to a person by typing their name. A mined person takes the `person_keys` of the
conversation's participant the quote names (`from_turn`, `from_display_name`), which the
conversation's writer identified; a name is never looked up anywhere else.
`served_addresses` gives each keyed person the address the reader's own reach resolves
(`person_identity.addresses`), one lookup for a page.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from itertools import batched

from server.core.error_summary import error_summary
from server.core.keyed_hash import CONTACT_RE
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, normalize_name
from server.memory.app import entity_read, person_identity
from server.memory.domain.decision_people import (
    NAME_CHARS,
    People,
    PeopleAddresses,
    PersonRef,
    names_person,
)
from server.memory.domain.entity_kinds import names_entity_address
from server.memory.domain.person_identity import IDENTITIES_MAX, PersonIdentity, identity_keys
from server.observability import degradations

log = logging.getLogger(__name__)


async def identify_sent(org: str, values: Iterable[str]) -> dict[str, PersonRef]:
    """value -> the person each non-empty value of `values` names: an email an account
    holds verified, or a person address whose record the caller reads, with the first
    PERSON_KEYS_MAX of the person's keys; any other value with none. A person is named by
    the first display name of their person record as the caller reads it, else by the
    value sent. A lookup that fails keys nothing and notes `decision_people:
    person_unread`."""
    sent = [v for v in dict.fromkeys(values) if v]
    found = await asyncio.gather(*(_person(org, v) for v in sent))
    return dict(zip(sent, found, strict=True))


async def _person(org: str, value: str) -> PersonRef:
    try:
        if CONTACT_RE.fullmatch(value):
            identity = await person_identity.identify_principal(org, value)
            name = await _resolved_name(org, identity)
        elif names_entity_address(value):
            found, name = await asyncio.gather(
                person_identity.keys_of_address(org, value), _record_name(org, value)
            )
            identity = found or PersonIdentity()
        else:
            return PersonRef(value[:NAME_CHARS])
    except Exception as e:  # noqa: BLE001 — an unread identity leaves the person a name
        log.warning("decision.record: a person not identified: %s", error_summary(e))
        degradations.partial("decision_people", "person_unread", e)
        return PersonRef(value[:NAME_CHARS])
    keys, _ = identity_keys(identity.keys, ())
    return PersonRef((name or value)[:NAME_CHARS], keys)


async def _resolved_name(org: str, identity: PersonIdentity) -> str:
    """The display name of the person record the caller's reach resolves for `identity`
    (`person_identity.addresses`); '' when it resolves none, with no read for an identity
    with no keys."""
    if not identity.keys:
        return ""
    (address,) = await person_identity.addresses(org, [identity])
    return await _record_name(org, address) if address else ""


async def _record_name(org: str, address: str) -> str:
    """The first display name of the person record a read of `address` serves the caller;
    '' when it reads none or the record has no name."""
    served = (await entity_read.served_records(org, [address])).get(address)
    return next(iter(served.record.names), "") if served is not None else ""


def from_turn(turn_map: TurnMap, turn: Turn, name: str) -> PersonRef:
    """`name` as a quote said in `turn` names a person, keyed as the participant of
    `turn_map` it names: the turn's speaker for the speaker's own label, else the one
    person participant named `name`, else the one whose name holds every word of it
    ("Dana" of "Dana Lee"). A name no participant answers to, or several do, keeps no
    keys."""
    wanted = normalize_name(name)
    if wanted == normalize_name(turn.speaker):
        ref = turn.speaker_ref
        return _keyed(name, turn_map.participants[ref : ref + 1] if ref >= 0 else ())
    named = [p for p in turn_map.participants if not p.non_human and names_person(p.name, name)]
    return _keyed(name, [p for p in named if normalize_name(p.name) == wanted] or named)


def from_display_name(turn_map: TurnMap | None, name: str) -> PersonRef:
    """`name`, an issue's assignee as its head names them, keyed as the one person
    participant of the issue's `turn_map` with that display name: an assignee who never
    wrote in the thread, or a name two participants share, keeps no keys."""
    wanted = normalize_name(name)
    people = turn_map.participants if turn_map is not None else ()
    return _keyed(name, [p for p in people if not p.non_human and normalize_name(p.name) == wanted])


def _keyed(name: str, found: Sequence[Participant]) -> PersonRef:
    """`name` with the person keys of the one participant `found` holds; none for no one,
    several, or a bot, app or integration account."""
    one = found[0] if len(found) == 1 and not found[0].non_human else None
    return PersonRef(name[:NAME_CHARS], one.person_keys if one is not None else ())


async def served_addresses(org: str, people: Sequence[People]) -> list[PeopleAddresses]:
    """Each of `people`'s person addresses for the caller, in order: one lookup of every
    keyed person of the page, in chunks of IDENTITIES_MAX, and none when no person holds
    keys. A lookup that fails serves no address and notes `decision_people: person_unread`:
    the addresses are optional, and the decisions are served without them."""
    keyed = list(
        dict.fromkeys(
            ref.keys
            for p in people
            for ref in (p.decision_maker, p.owner)
            if ref is not None and ref.keys
        )
    )
    if not keyed:
        return [PeopleAddresses()] * len(people)
    found: dict[tuple[str, ...], str | None] = {}
    try:
        for chunk in batched(keyed, IDENTITIES_MAX):
            got = await person_identity.addresses(org, [PersonIdentity(k) for k in chunk])
            found.update(zip(chunk, got, strict=True))
    except Exception as e:  # noqa: BLE001 — a person lookup must not fail a decision read
        degradations.partial("decision_people", "person_unread", e)
        return [PeopleAddresses()] * len(people)

    def address(ref: PersonRef | None) -> str | None:
        return found.get(ref.keys) if ref is not None and ref.keys else None

    return [PeopleAddresses(address(p.decision_maker), address(p.owner)) for p in people]
