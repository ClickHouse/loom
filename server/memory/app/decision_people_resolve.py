"""Who a decision's people fields name: linked by person keys when written, served as each
reader's own person address when read (docs/features/tasks-and-decisions.md, "Who
decided, who owns it").

`identify_sent` keys a value a caller sent only when it names a person verifiably: an email
an account holds verified (`person_identity.identify_principal`), or a person address whose
record the caller reads (`person_identity.keys_of_address`). Any other text, an email no
account holds verified included, stays a name with no keys, so no caller links a decision
to a person by typing their name. `served_addresses` gives each keyed person the address
the reader's own reach resolves (`person_identity.addresses`), one lookup for a page.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from itertools import batched

from server.core.error_summary import error_summary
from server.core.keyed_hash import CONTACT_RE
from server.memory.app import person_identity
from server.memory.domain.decision_people import NAME_CHARS, People, PeopleAddresses, PersonRef
from server.memory.domain.entity_kinds import names_entity_address
from server.memory.domain.person_identity import IDENTITIES_MAX, PersonIdentity, identity_keys
from server.observability import degradations

log = logging.getLogger(__name__)


async def identify_sent(org: str, values: Iterable[str]) -> dict[str, PersonRef]:
    """value -> the person each non-empty value of `values` names, as its name and the
    first PERSON_KEYS_MAX of its person keys: those of an email an account holds verified,
    or of a person address whose record the caller reads; none for any other value. A
    lookup that fails keys nothing and notes `decision_people: person_unread`."""
    sent = [v for v in dict.fromkeys(values) if v]
    found = await asyncio.gather(*(_keys_of(org, v) for v in sent))
    return {v: PersonRef(v[:NAME_CHARS], keys) for v, keys in zip(sent, found, strict=True)}


async def _keys_of(org: str, value: str) -> tuple[str, ...]:
    try:
        if CONTACT_RE.fullmatch(value):
            identity: PersonIdentity | None = await person_identity.identify_principal(org, value)
        elif names_entity_address(value):
            identity = await person_identity.keys_of_address(org, value)
        else:
            return ()
    except Exception as e:  # noqa: BLE001 — an unread identity leaves the person a name
        log.warning("decision.record: a person not identified: %s", error_summary(e))
        degradations.partial("decision_people", "person_unread", e)
        return ()
    return identity_keys(identity.keys, ())[0] if identity is not None else ()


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
